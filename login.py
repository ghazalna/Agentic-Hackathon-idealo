"""One-time idealo MCP login + connection check.

Run:  .venv/bin/python login.py
A browser window opens for the idealo MCP login (this is NOT your idealo.de account).
Tokens are cached in ~/.budgetbasket/oauth.json for the Streamlit app.
"""

import asyncio
import json
import logging
import sys

from idealo_client import IdealoError, idealo_session

log = logging.getLogger("login")


async def main(query: str) -> None:
    async with idealo_session() as idealo:
        tools = await idealo._session.list_tools()
        log.info("Connected. Tools: %s", ", ".join(t.name for t in tools.tools))
        data = await idealo.search_products(query)
        results = data.get("results", [])
        log.info("Live search for '%s' (DE): %d results", query, len(results))
        for r in results[:3]:
            log.info("  - %s | %s | %s | offers: %s", r.get("name"), r.get("price"), r.get("itemType"),
                     r.get("totalOfferCount"))
        if "--dump" in sys.argv and results:
            log.info("%s", json.dumps(results[0], indent=2, ensure_ascii=False)[:3000])
            offers = await idealo.get_product_offers(results[0]["productRef"], results[0].get("itemType", "PRODUCT"))
            log.info("%s", json.dumps(offers, indent=2, ensure_ascii=False)[:4000])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    q = next((a for a in sys.argv[1:] if not a.startswith("--")), "Wasserkocher")
    try:
        asyncio.run(main(q))
    except IdealoError as e:
        sys.exit(f"ERROR: {e}")
