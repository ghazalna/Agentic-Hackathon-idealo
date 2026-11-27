"""Minimal idealo MCP client (official MCP Python SDK, OAuth 2.0 + PKCE + DCR).

No secrets live in this code. On first use a browser window opens for the idealo
MCP login; the resulting tokens are cached in ~/.budgetbasket/oauth.json
(readable only by the current user) and refreshed automatically by the SDK.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken

MCP_URL = "https://mcp.idealo.com/mcp"
COUNTRY = "DE"
CALLBACK_PORT = 6274  # the callback port idealo allows (see official guide)
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/callback"
STORE_PATH = Path.home() / ".budgetbasket" / "oauth.json"
MIN_CALL_INTERVAL = 0.4  # seconds -> stays under the Trial limit of 3 req/s
LOGIN_TIMEOUT = 180  # seconds to finish the browser login

logger = logging.getLogger(__name__)

# Bearer tokens, JWTs and long opaque strings, plus URL query strings (login parameters).
_SENSITIVE = re.compile(r"(?i)bearer\s+\S+|eyJ[\w-]+\.[\w-]+\.[\w-]*|\b[\w-]{40,}\b|(?<=\?)[^\s'\"]+")


def redact(text: str) -> str:
    """Masks anything token-like before text is shown in the UI or written to a log."""
    return _SENSITIVE.sub("<redacted>", text)


def summarize(text: str, limit: int = 120) -> str:
    """Short, sanitized summary of a server message for the UI (never the raw body).

    For JSON bodies only the human-readable message field is used; whitespace is collapsed,
    the result is cut to `limit` characters and anything token-like is masked.
    """
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            text = next((str(data[k]) for k in ("message", "error_description", "error", "detail")
                         if data.get(k)), "no message")
    except (json.JSONDecodeError, TypeError):
        # Not JSON: only a single short plain-text line is shown, never HTML or a stack trace.
        raw = str(text).strip()
        if "\n" in raw or "<" in raw or "Traceback" in raw or len(raw) > limit:
            return "no readable message"
    text = " ".join(str(text).split())
    if "Traceback" in text or "<" in text:
        return "no readable message"
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return redact(text) or "no message"


class IdealoError(Exception):
    """Raised for connection, auth or tool errors, with a user-friendly message."""


# --------------------------------------------------------------------------- auth
class FileTokenStorage(TokenStorage):
    """Stores OAuth tokens + registered client info in a user-only JSON file."""

    def _load(self) -> dict:
        try:
            return json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict) -> None:
        STORE_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        STORE_PATH.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(STORE_PATH, 0o600)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._load().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        # Absolute expiry, so a later process knows when the access token stops working.
        data["expires_at"] = time.time() + tokens.expires_in if tokens.expires_in else None
        self._save(data)

    def get_expires_at(self) -> float | None:
        return self._load().get("expires_at")

    def get_oauth_metadata(self) -> OAuthMetadata | None:
        raw = self._load().get("oauth_metadata")
        return OAuthMetadata.model_validate(raw) if raw else None

    def set_oauth_metadata(self, metadata: OAuthMetadata) -> None:
        data = self._load()
        data["oauth_metadata"] = metadata.model_dump(mode="json", exclude_none=True)
        self._save(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
        self._save(data)


def has_cached_login() -> bool:
    return "tokens" in FileTokenStorage()._load()


class _CallbackCatcher:
    """Tiny one-shot localhost server that receives the OAuth redirect."""

    def __init__(self) -> None:
        self.params: dict[str, str] = {}
        self.done = threading.Event()

    def serve_once(self) -> None:
        catcher = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                query = parse_qs(urlparse(self.path).query)
                catcher.params = {k: v[0] for k, v in query.items()}
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    "<h3>BudgetBasket is connected to idealo. You can close this tab.</h3>".encode()
                )
                catcher.done.set()

            def log_message(self, *args):
                pass

        server = HTTPServer(("localhost", CALLBACK_PORT), Handler)
        server.timeout = 1
        deadline = time.time() + LOGIN_TIMEOUT
        while not self.done.is_set() and time.time() < deadline:
            server.handle_request()
        server.server_close()


class _BrowserLogin:
    """Opens the idealo login in the browser and waits for the redirect (one per auth provider)."""

    def __init__(self) -> None:
        self._catcher: _CallbackCatcher | None = None

    async def redirect(self, authorization_url: str) -> None:
        self._catcher = _CallbackCatcher()
        threading.Thread(target=self._catcher.serve_once, daemon=True).start()
        # Only the endpoint is logged; the full URL carries one-time login parameters.
        logger.info("Opening the browser for the idealo MCP login (%s).", urlparse(authorization_url).netloc)
        if not webbrowser.open(authorization_url):
            raise IdealoError("Could not open a browser for the idealo login. Run login.py on a desktop.")

    async def callback(self) -> AuthorizationCodeResult:
        if self._catcher is None:
            raise IdealoError("idealo login callback arrived before the login was started.")
        await anyio.to_thread.run_sync(self._catcher.done.wait, LOGIN_TIMEOUT)
        params = self._catcher.params
        if "code" not in params:
            raise IdealoError(f"idealo login did not complete: {summarize(params.get('error', 'timed out'), 60)}")
        return AuthorizationCodeResult(code=params["code"], state=params.get("state"), iss=params.get("iss"))


class _PersistentOAuthProvider(OAuthClientProvider):
    """Restores token expiry and auth-server metadata when tokens are loaded from disk.

    Works around two gaps in the SDK (mcp 2.3.0) when a new process starts with stored tokens:
    * it leaves the expiry unset, so an expired access token counts as valid and is never refreshed.
      idealo answers that token with HTTP 403 (not 401), which the SDK does not treat as an auth
      failure, so every call fails with "Server returned an error response".
    * it has no auth-server metadata, so a refresh goes to the guessed URL /token instead of idealo's
      real token endpoint (/oauth2/token), fails, and forces a full browser login every hour.
    """

    async def _handle_oauth_metadata_response(self, response) -> None:
        await super()._handle_oauth_metadata_response(response)
        if self.context.oauth_metadata is not None:
            self.context.storage.set_oauth_metadata(self.context.oauth_metadata)

    async def _initialize(self) -> None:
        await super()._initialize()
        if self.context.oauth_metadata is None:
            self.context.oauth_metadata = self.context.storage.get_oauth_metadata()
        if self.context.current_tokens is not None:
            expires_at = self.context.storage.get_expires_at()
            # Unknown expiry (file written by an older version) -> treat as expired and refresh.
            # Must be truthy: the SDK reads a falsy expiry as "never expires".
            self.context.token_expiry_time = (expires_at - 60) if expires_at else 1.0


def _auth_provider(storage: FileTokenStorage | None = None,
                   login: _BrowserLogin | None = None) -> OAuthClientProvider:
    """Builds the OAuth provider. Storage and login flow can be injected (e.g. in tests)."""
    storage = storage or FileTokenStorage()
    login = login or _BrowserLogin()
    return _PersistentOAuthProvider(
        server_url=MCP_URL,
        client_metadata=OAuthClientMetadata(
            client_name="BudgetBasket (hackathon prototype)",
            redirect_uris=[REDIRECT_URI],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=storage,
        redirect_handler=login.redirect,
        callback_handler=login.callback,
    )


# ------------------------------------------------------------------------ session
class IdealoSession:
    """Thin wrapper: rate-limited, JSON-decoded tool calls."""

    def __init__(self, session: ClientSession):
        self._session = session
        self._last_call = 0.0
        self.calls_made = 0

    async def call(self, tool: str, args: dict[str, Any]) -> dict:
        wait = MIN_CALL_INTERVAL - (time.monotonic() - self._last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = time.monotonic()
        self.calls_made += 1
        result = await self._session.call_tool(tool, {"country": COUNTRY, **args})
        text = " ".join(getattr(c, "text", "") for c in result.content)
        if result.is_error:
            logger.warning("idealo tool %s error: %s", tool, summarize(text, 300))
            raise IdealoError(f"idealo tool '{tool}' returned an error: {summarize(text)}")
        if isinstance(result.structured_content, dict):
            return result.structured_content
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("Unexpected response from idealo tool %s: %s", tool, summarize(text, 300))
            raise IdealoError(f"idealo tool '{tool}' sent a response the app could not read.") from exc

    async def search_products(self, query: str, max_price: float | None = None,
                              category_id: str | None = None) -> dict:
        args: dict[str, Any] = {"query": query}
        filters: dict[str, Any] = {}
        if max_price:
            filters.update(maxPrice=int(max_price), availableOnly=True)
        if category_id:
            filters["includeCategories"] = [category_id]
        if filters:
            args["filters"] = filters
        return await self.call("search_products", args)

    async def get_product_offers(self, product_ref: str, item_type: str = "PRODUCT") -> dict:
        return await self.call("get_product_offers", {"productRef": product_ref, "type": item_type})

    async def get_product_price_history(self, product_ref: str, item_type: str = "PRODUCT") -> dict:
        return await self.call("get_product_price_history", {"productRef": product_ref, "type": item_type})


@asynccontextmanager
async def idealo_session(auth: httpx2.Auth | None = None,
                         transport: httpx2.AsyncBaseTransport | None = None):
    """Open an authenticated MCP session to idealo.

    `auth` defaults to the cached-OAuth provider and `transport` to real HTTP; both can be injected
    (e.g. a mock transport in tests).
    """
    statuses: list[int] = []  # the MCP SDK hides HTTP status codes, so we note them here
    mcp_errors: list[str] = []  # status + body of failed MCP-endpoint responses (never token responses)

    async def _note_status(response) -> None:
        statuses.append(response.status_code)
        if response.status_code >= 400 and str(response.request.url).startswith(MCP_URL):
            body = (await response.aread()).decode(errors="replace").strip()
            logger.warning("idealo MCP HTTP %s: %s", response.status_code, summarize(body, 300))
            mcp_errors.append(f"HTTP {response.status_code}: {summarize(body)}")

    try:
        async with httpx2.AsyncClient(auth=auth or _auth_provider(), transport=transport,
                                      timeout=httpx2.Timeout(30, read=60),
                                      event_hooks={"response": [_note_status]}) as http:
            async with streamable_http_client(MCP_URL, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield IdealoSession(session)
    except IdealoError:
        raise
    except Exception as exc:  # network, OAuth, protocol errors
        if 429 in statuses:
            raise IdealoError(
                "idealo's usage limit is reached (the Trial plan allows 500 calls per day and 3 per "
                "second). Please try again later. Searches from the last 10 minutes still work, "
                "because their results are saved.") from exc
        # anyio may wrap errors in exception groups; surface the innermost message
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            exc = exc.exceptions[0]
        detail = f" (server said: {mcp_errors[-1]})" if mcp_errors else ""
        if 401 in statuses or 403 in statuses:
            raise IdealoError(
                f"idealo refused this app's login{detail}. Run `.venv/bin/python login.py` to log in "
                "again (delete ~/.budgetbasket/oauth.json first if that doesn't help).") from exc
        logger.warning("idealo MCP request failed: %s: %s", type(exc).__name__, summarize(str(exc), 300))
        raise IdealoError(f"Could not reach idealo MCP ({type(exc).__name__}){detail}. "
                          "Check your internet connection and try again.") from exc


# ------------------------------------------------------------------------ helpers
def parse_eur(value: Any) -> float | None:
    """'1.059,00 €' -> 1059.0 ; returns None when missing/unparseable."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d,.\-]", "", str(value))
    if not cleaned:
        return None
    cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None
