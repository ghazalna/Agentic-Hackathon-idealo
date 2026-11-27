"""One-time idealo MCP login + connection check.

Run:  .venv/bin/python login.py
A browser window opens for the idealo MCP login (this is NOT your idealo.de account).
Tokens are cached in ~/.budgetbasket/oauth.json for the Streamlit app.
"""

import asyncio
import json
import sys

from idealo_client import IdealoError, idealo_session


async def main(query: str) -> None:
    async with idealo_session() as idealo:
        tools = await idealo._session.list_tools()
        print("Connected. Tools:", ", ".join(t.name for t in tools.tools))
        data = await idealo.search_products(query)
        results = data.get("results", [])
        print(f"Live search for '{query}' (DE): {len(results)} results")
        for r in results[:3]:
            print(f"  - {r.get('name')} | {r.get('price')} | {r.get('itemType')} | offers: {r.get('totalOfferCount')}")
        if "--dump" in sys.argv and results:
            print(json.dumps(results[0], indent=2, ensure_ascii=False)[:3000])
            offers = await idealo.get_product_offers(results[0]["productRef"], results[0].get("itemType", "PRODUCT"))
            print(json.dumps(offers, indent=2, ensure_ascii=False)[:4000])


if __name__ == "__main__":
    q = next((a for a in sys.argv[1:] if not a.startswith("--")), "Wasserkocher")
    try:
        asyncio.run(main(q))
    except IdealoError as e:
        sys.exit(f"ERROR: {e}")
