# BudgetBasket 🧺

Enter up to 15 things you need, a budget in euros (shipping included) and, optionally, the date
you need them by. BudgetBasket builds five baskets from **live idealo.de offers**: best use of
budget, cheapest, best rated, best quality and fastest delivery. Every product shows its price
including shipping and the date it arrives by. Data comes from idealo.de (marketplace DE) via the
official idealo MCP server.

video :https://www.loom.com/share/09ab10b3f8ff46b5834995a7ef885e47


## Requirements

* Python 3.11 or newer
* A desktop browser on the same machine (for the one-time idealo MCP login)
* Port 6274 free during login

## Setup (once)

```bash
git clone https://github.com/ghazalna/Agentic-Hackathon-idealo.git budgetbasket && cd budgetbasket
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python login.py        # opens the browser for the idealo MCP login, runs a test search
```

The idealo MCP login is free (Trial tier) and is **not** your idealo.de website account.

## Run

```bash
.venv/bin/streamlit run app.py
```

## How it works

1. `search_products` without a price limit to find which category the need belongs to (e.g. *Laptop* →
   Notebooks) and what it normally costs. If the term doesn't point to one category (e.g. a typo), the
   app says so instead of guessing.
2. `search_products` again, only in that category, with `maxPrice` = budget (available only). Results
   priced far below the normal price (parts, accessories) are dropped. Keeps the top 3. If none are
   left, the app shows "nothing found" for that need at this price.
3. `get_product_offers` once per candidate (first page of offers). Keeps the cheapest offer (price plus
   `minShippingCost`) and, if another offer arrives sooner, the fastest one too. "Arrives by" is the
   offer's `lateDeliveryDate`.
4. Optional "Need it by" date: drops offers that might arrive later or have no delivery date.
5. Builds one basket per goal, each within budget:
   * **Best use of budget**: as close to the budget as possible (to the cent).
   * **Cheapest**: lowest total incl. shipping.
   * **Best rated**: highest user ratings, shrunk towards 4.0 when there are few reviews.
   * **Best quality**: best test grades (1.0 = best; no grade counts as 4.0).
   * **Fastest delivery**: earliest date by which everything has arrived, then cheapest.

   If nothing fits, shows the cheapest combination and how far over budget it is.
6. Optional: `get_product_price_history` once per product that ends up in any basket, as price context.

A run uses about 5 MCP calls per need plus up to one price-history call per chosen product
(roughly 75–120 for 15 needs), at most ~2.5 calls per second (Trial limit: 3/s, 500/day).
Results are cached for 10 minutes, and changing only the "Need it by" date doesn't call idealo again.

## Auth and secrets

* OAuth 2.0 with PKCE and Dynamic Client Registration via the MCP Python SDK. There are no keys
  or passwords in the code.
* idealo only allows the loopback callback `http://localhost:6274/callback` (the port from the
  official guide), so port 6274 must be free during login.
* Tokens are cached in `~/.budgetbasket/oauth.json` (mode 600), outside the project folder, so
  they can't be committed. Delete that file to log out.
* The access token lasts 1 hour. The app saves its expiry and idealo's token endpoint, so a new
  process refreshes it with the stored refresh token instead of asking you to log in again.
  (The MCP SDK alone doesn't do this, and idealo answers an expired token with HTTP 403.)
* Errors in the app show the HTTP status and a short, sanitized summary of idealo's message
  (never raw response bodies, raw exception text or stack traces). Tokens, JWTs and URL query
  parameters are masked before anything is shown in the app or written to a log.

## Code quality

Checked with [Norma by Quality Clouds](https://norma.qualityclouds.com): the scan's issues
(file handling, `assert` used for runtime checks, `print()` instead of logging, naive datetimes,
global state) were fixed.

### Norma policy

Applied in Norma to this repository: **Files agents must not change** (agent policy).

| Path | Why it's protected |
|---|---|
| `oauth.json` | Holds OAuth tokens; coding agents must never create or change it in the repo. |
| `.gitignore` | Keeps `oauth.json` and the virtualenv out of GitHub; agents must not remove those rules. |

Any coding agent connected to Norma's MCP server is warned when it tries to change these files.

The goal behind it is wider than Norma can check today, so the code enforces the rest itself:
tokens, JWTs and OAuth URL values (`code`, `state`, `code_challenge`) never appear in source code,
logs or messages shown to users. Tokens live outside the repo in `~/.budgetbasket/oauth.json`
(owner-only permissions), and `redact()` and `summarize()` in `idealo_client.py` turn server errors
into the HTTP status plus a short, sanitized summary (never raw response bodies, raw exception text
or stack traces).
