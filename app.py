"""BudgetBasket – budget-aware shopping baskets built on live idealo MCP data.

Start:  .venv/bin/streamlit run app.py
"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import statistics
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st
from PIL import Image, ImageOps

from basket import Basket, Candidate, build_baskets, cheaper_alternatives, explain
from idealo_client import IdealoError, has_cached_login, idealo_session, parse_eur

MAX_NEEDS = 15
# Per need: 2 searches + up to 3 offer lookups, so 15 needs ≈ 75 MCP calls,

CANDIDATES_PER_ITEM = 3
MIN_CATEGORY_SHARE = 0.5  # a term must point mostly to one category, else we say we didn't understand it


# ------------------------------------------------------------------ data fetching
def _arrival(offer: dict) -> date | None:
    """Latest expected delivery date idealo gives for the offer."""
    raw = (offer.get("delivery") or {}).get("lateDeliveryDate")
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _offer_options(offers: list[dict]) -> list[tuple[dict, float, float | None, str]]:
    """The cheapest offer (price + shipping) and, if it arrives sooner, the fastest one."""
    priced = []
    for o in offers:
        price = parse_eur(o.get("price"))
        if price is None:
            continue
        ship = 0.0 if o.get("hasAlwaysFreeShipping") else parse_eur(o.get("minShippingCost"))
        priced.append((o, price, ship))
    if not priced:
        return []
    def when(x) -> date:
        return _arrival(x[0]) or date.max

    cheap = min(priced, key=lambda x: (x[1] + (x[2] or 0.0), x[2] is None, when(x)))
    fast = min(priced, key=lambda x: (when(x), x[1] + (x[2] or 0.0)))
    if when(fast) < when(cheap):
        return [(*cheap, "cheapest"), (*fast, "fastest")]
    return [(*cheap, "cheapest and fastest" if when(cheap) < date.max else "cheapest")]


def _grade(result: dict) -> float | None:
    raw = (result.get("testReportsSummary") or {}).get("grade")
    try:
        return float(str(raw).replace(",", ".")) if raw else None
    except ValueError:
        return None


async def _resolve_need(idealo, item: str) -> tuple[str, str, float, float] | None:
    """Work out which idealo category the user means and what that kind of product normally costs.

    A search without a price limit shows the real thing (e.g. "Laptop" → Notebooks, 299–1,360 €).
    Returns (category id, category name, price floor, typical starting price), or None when idealo
    can't map the term to one category (typos like "loptop" scatter across bags, shoes, …).
    """
    data = await idealo.search_products(item)
    cats = data.get("availableCategories") or []
    if not cats:
        return None
    # amount 0 on a single entry = idealo matched the term directly to that category.
    if not (len(cats) == 1 and not cats[0].get("amount")):
        top = max(cats, key=lambda c: c.get("amount") or 0)
        if (top.get("amount") or 0) < MIN_CATEGORY_SHARE * sum(c.get("amount") or 0 for c in cats):
            return None
        cats = [top]
    prices = sorted(p for p in (parse_eur(r.get("price")) for r in data.get("results", [])) if p)
    if not prices:
        return cats[0]["categoryId"], cats[0]["categoryName"], 0.0, 0.0
    # Anything far below what this kind of product normally costs is a part or accessory.
    floor = min(0.5 * prices[0], 0.25 * statistics.median(prices))
    return cats[0]["categoryId"], cats[0]["categoryName"], floor, prices[0]


async def _fetch(items: list[str], budget: float):
    pools: list[list[Candidate]] = []
    issues: list[str] = []
    async with idealo_session() as idealo:
        for item in items:
            resolved = await _resolve_need(idealo, item)
            if resolved is None:
                issues.append(f"Couldn't tell what kind of product “{item}” is. Check the spelling, "
                              "or try a German term (e.g. *Notebook*, *Wasserkocher*).")
                pools.append([])
                continue
            cat_id, cat_name, floor, typical_from = resolved
            data = await idealo.search_products(item, max_price=budget, category_id=cat_id)
            results = [r for r in data.get("results", []) if r.get("productRef")
                       and (parse_eur(r.get("price")) or 0) >= floor][:CANDIDATES_PER_ITEM]
            if not results:
                hint = f" The usual ones start around €{typical_from:.0f}." if typical_from > budget else ""
                issues.append(f"Nothing found for “{item}” ({cat_name}) within €{budget:.0f}.{hint}")
                pools.append([])
                continue
            pool = []
            for rank, r in enumerate(results):
                item_type = r.get("itemType") or "PRODUCT"
                offers = (await idealo.get_product_offers(r["productRef"], item_type)).get("offers", [])
                options = _offer_options(offers)
                if not options:
                    issues.append(f"No priced offers returned for “{r.get('name')}”; skipped.")
                    continue
                reviews = r.get("userReviewsSummary") or {}
                for offer, price, ship, kind in options:
                    pool.append(Candidate(
                        item=item, rank=rank, name=r.get("name", "?"),
                        product_ref=r["productRef"], item_type=item_type, product_url=r.get("url"),
                        price=price, shipping=ship,
                        shop=(offer.get("shop") or {}).get("name"),
                        offer_url=offer.get("relocatorUrl"),
                        delivery=(offer.get("delivery") or {}).get("deliveryText"),
                        arrives_by=_arrival(offer), offer_kind=kind, offers_seen=len(offers),
                        avg_rating=reviews.get("averageRating"),
                        review_count=reviews.get("totalReviewCount") or 0,
                        test_grade=_grade(r), image_url=r.get("imageUrl"),
                    ))
            if not pool:
                issues.append(f"Found products for “{item}” but none had usable offers.")
            pools.append(pool)
        calls = idealo.calls_made
    return pools, issues, calls


async def _fetch_history(products: tuple[tuple[str, str], ...]):
    out: dict[str, tuple[float, float, int]] = {}
    async with idealo_session() as idealo:
        for ref, item_type in products:
            try:
                hist = await idealo.get_product_price_history(ref, item_type)
            except IdealoError:
                continue
            trend = hist.get("priceTrend") or {}
            stats = trend.get("statistics") or {}
            low, avg = parse_eur(stats.get("minPrice")), parse_eur(stats.get("avgPrice"))
            if low and avg:
                out[ref] = (low, avg, round(float(trend.get("periodDays") or 30)))
        calls = idealo.calls_made
    return out, calls


@st.cache_data(ttl=600, show_spinner=False)
def build(items: tuple[str, ...], budget: float):
    """Cached for 10 min so repeated demo clicks don't burn idealo rate limits."""
    pools, issues, calls = asyncio.run(_fetch(list(items), budget))
    return pools, issues, calls, datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")  # tz-aware, shown in local time


@st.cache_data(ttl=600, show_spinner=False)
def price_history(products: tuple[tuple[str, str], ...]):
    return asyncio.run(_fetch_history(products))


def _price_note(c: Candidate, history: dict) -> str | None:
    if c.product_ref not in history:
        return None
    low, avg, days = history[c.product_ref]
    verdict = "at or near its" if c.price <= low * 1.03 else "above its"
    return f"Price history: €{c.price:.2f} is {verdict} {days}-day low (low €{low:.2f}, average €{avg:.2f})."


def _day(d: date | None) -> str:
    return d.strftime("%a %d.%m.%Y") if d else "unknown"


# ---------------------------------------------------------------------------- UI
GOAL_ICONS = {
    "closest": ":material/target:",
    "cheapest": ":material/savings:",
    "best_rated": ":material/star:",
    "best_quality": ":material/workspace_premium:",
    "fastest": ":material/local_shipping:",
}

# Colours come from .streamlit/config.toml; this CSS only adds what the theme can't (hero banner,
# image tiles). It uses translucent tints so it works in both light and dark mode.
CSS = """
<style>
/* idealo brand: navy #083761, orange #FF6600 */
.bb-hero {
  padding: 1.75rem 2rem; border-radius: 1.1rem; margin: 0 0 1.25rem; text-align: center;
  background: linear-gradient(120deg, rgba(8,55,97,.14) 0%, rgba(255,102,0,.14) 100%);
  border: 1px solid rgba(8,55,97,.20);
}
.bb-logo {
  display: inline-block; background: #fff; border-radius: .8rem; padding: .6rem 1rem;
  margin-bottom: .8rem; box-shadow: 0 1px 3px rgba(8,55,97,.15);
}
.bb-logo img { display: block; height: 52px; width: auto; }
.bb-hero h1 { margin: 0; padding: 0; font-size: 2.5rem; line-height: 1.15; }
.bb-hero p { margin: .4rem auto 0; font-size: 1.05rem; opacity: .8; max-width: 52rem; }
.bb-chips { margin-top: .9rem; display: flex; flex-wrap: wrap; gap: .45rem; justify-content: center; }
.bb-chips span {
  padding: .25rem .75rem; border-radius: 999px; font-size: .85rem; font-weight: 500;
  background: rgba(255,102,0,.10); border: 1px solid rgba(255,102,0,.35);
}
/* product photos sit on white tiles so they look consistent in light and dark mode */
[data-testid="stImage"] img {
  background: #fff; border-radius: .75rem; padding: .5rem;
  max-height: 170px; object-fit: contain;
}
</style>
"""


def _short_day(d: date | None) -> str:
    return d.strftime("%a %d.%m.") if d else "unknown"


@st.cache_resource
def _logo_data_uri() -> str:
    """images.png with its white margins trimmed, as an inline data URI."""
    with Image.open(Path(__file__).with_name("images.png")) as src:
        img = src.convert("RGB")
    bbox = ImageOps.invert(img).getbbox()  # bounds of the non-white content
    if bbox:
        pad = 6
        img = img.crop((max(bbox[0] - pad, 0), max(bbox[1] - pad, 0),
                        min(bbox[2] + pad, img.width), min(bbox[3] + pad, img.height)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


st.set_page_config(page_title="Budget Basket", page_icon=str(Path(__file__).with_name("images.png")), layout="wide")
st.html(CSS)
st.html(f"""
<div class="bb-hero">
  <div class="bb-logo"><img src="{_logo_data_uri()}" alt="idealo"></div>
  <h1>Budget Basket</h1>
  <p>Tell us what you need and your budget. We compare <b>live idealo.de offers</b> and build
     five baskets for you, with shipping included and delivery dates shown.</p>
  <div class="bb-chips">
    <span>Best use of budget</span><span>Cheapest</span><span>Best rated</span>
    <span>Best quality</span><span>Fastest delivery</span>
  </div>
</div>
""")

# Need fields: each has a stable id so typed text survives adding/removing other fields.
if "need_ids" not in st.session_state:
    st.session_state.need_ids, st.session_state.next_need_id = [0], 1


def _add_need() -> None:
    st.session_state.need_ids.append(st.session_state.next_need_id)
    st.session_state.next_need_id += 1


def _remove_need(need_id: int) -> None:
    st.session_state.need_ids.remove(need_id)


with st.container(border=True):
    left, right = st.columns([3, 2], gap="large")
    with left:
        st.subheader(":material/checklist: What do you need?")
        st.caption("German search terms (e.g. *Wasserkocher*, *Toaster*, *Kochtopf*) work best on idealo.de.")
        examples = ["Wasserkocher", "Toaster", "Kochtopf"]
        needs = []
        ids = st.session_state.need_ids
        for i, need_id in enumerate(ids):
            field, remove = st.columns([10, 1], vertical_alignment="bottom")
            needs.append(field.text_input(f"Need #{i + 1}", key=f"need_{need_id}",
                                          placeholder=examples[i] if i < len(examples) else ""))
            remove.button("", icon=":material/close:", key=f"remove_{need_id}", help="Remove this need",
                          width="stretch", disabled=len(ids) == 1, on_click=_remove_need, args=(need_id,))
        st.button("Add need", icon=":material/add:", type="tertiary", on_click=_add_need,
                  disabled=len(ids) >= MAX_NEEDS, help=f"Up to {MAX_NEEDS} needs")
    with right:
        st.subheader(":material/tune: Your limits")
        budget = st.number_input("Total budget incl. shipping (€)", min_value=1.0, value=120.0, step=5.0)
        need_by = st.date_input("Need it by (optional)", value=None, min_value=date.today(),
                                format="DD.MM.YYYY",
                                help="Leave empty for any delivery date. When set, offers that might "
                                     "arrive later, or have no delivery date, are left out.")
        with_history = st.toggle("Add 30-day price context", value=True,
                                 help="One extra idealo call per chosen product.")
    submitted = st.button("Build my baskets", type="primary", icon=":material/shopping_basket:",
                          width="stretch")

if not has_cached_login():
    st.info("First run: a browser window will open for the idealo MCP login "
            "(or run `python login.py` before the demo).", icon=":material/login:")


def render_basket(b: Basket, pool_by_item: dict, history: dict, description: str) -> None:
    estimate = "" if b.shipping_complete else " (estimate)"
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Budget", f"€{b.budget:.2f}", border=True)
    m2.metric(f"Total incl. shipping{estimate}", f"€{b.total:.2f}", border=True)
    m3.metric("Left", f"€{b.remaining:.2f}", delta=None if b.fits else "over budget",
              delta_color="inverse", border=True)
    m4.metric("Everything arrives by", _day(b.arrives_by), border=True)
    st.caption(description)
    if b.note:
        st.info(b.note, icon=":material/info:")
    if not b.shipping_complete:
        st.info("Shipping cost was missing for at least one offer, so the total is an estimate "
                "and does not include that shipping.", icon=":material/local_shipping:")
    for c in b.picks:
        with st.container(border=True):
            img, body = st.columns([1, 5], gap="medium")
            if c.image_url:
                img.image(c.image_url, width="stretch")
            else:
                img.caption("No image")
            badges = f":green-badge[{c.item}]"
            if c.offer_kind == "fastest":
                badges += " :orange-badge[:material/bolt: Fastest offer]"
            if c.avg_rating:
                badges += f" :gray-badge[:material/star: {c.avg_rating:.1f} ({c.review_count})]"
            if c.test_grade:
                badges += f" :blue-badge[Test grade {c.test_grade:.1f}]".replace(".", ",")
            body.markdown(badges)
            body.markdown(f"#### [{c.name}]({c.product_url})")
            p1, p2, _ = body.columns([1, 1, 2])
            p1.metric("Price incl. shipping", f"€{c.total:.2f}" if c.shipping is not None else "unknown")
            p2.metric("Arrives by", _short_day(c.arrives_by))
            shipping = "free shipping" if c.shipping == 0 else (
                f"€{c.shipping:.2f} shipping" if c.shipping is not None else "shipping not provided")
            shop_line = (f"€{c.price:.2f} item + {shipping} · :material/storefront: "
                         f"**{c.shop or 'Unknown shop'}**")
            if c.delivery:
                shop_line += f" · delivery {c.delivery}"
            body.markdown(shop_line)
            if c.offer_url:
                body.link_button(f"View offer at {c.shop or 'shop'}", c.offer_url, icon=":material/open_in_new:")
            body.caption(f"Why: {explain(c, _price_note(c, history))}")
            alts = cheaper_alternatives(pool_by_item[c.item], c)
            if alts:
                body.caption("Cheaper options: " + " · ".join(
                    f"[{x.name}]({x.offer_url or x.product_url}) €{x.total:.2f} incl. shipping "
                    f"at {x.shop}, arrives {_short_day(x.arrives_by)}" for x in alts))


if submitted:
    items = tuple(n.strip() for n in needs if n.strip())
    if not items:
        st.warning("Please enter at least one thing you need.", icon=":material/edit:")
        st.stop()
    try:
        with st.spinner("Asking idealo for live products and offers…"):
            pools, issues, calls, fetched_at = build(items, float(budget))
    except IdealoError as e:
        st.error(f"Could not get data from idealo. {e}", icon=":material/cloud_off:")
        st.stop()

    issues = list(issues)
    if need_by:
        filtered = []
        for pool in pools:
            on_time = [c for c in pool if c.arrives_by and c.arrives_by <= need_by]
            if pool and not on_time:
                issues.append(f"No offer for “{pool[0].item}” is sure to arrive by "
                              f"{need_by:%d.%m.%Y}. Earliest: "
                              f"{_day(min((c.arrives_by for c in pool if c.arrives_by), default=None))}.")
            filtered.append(on_time)
        pools = filtered

    for msg in issues:
        st.warning(msg, icon=":material/search_off:")
    baskets, over = build_baskets(pools, float(budget))
    pool_by_item = {p[0].item: p for p in pools if p}

    if not baskets and over is None:
        st.error("Nothing found for what you asked within this budget.", icon=":material/search_off:")
        st.stop()

    history: dict = {}
    if with_history:
        chosen = [c for b in (baskets.values() if baskets else [over]) for c in b.picks]
        products = tuple(sorted({(c.product_ref, c.item_type) for c in chosen}))
        try:
            with st.spinner("Checking 30-day price history…"):
                history, history_calls = price_history(products)
            calls += history_calls
        except IdealoError as e:
            st.warning(f"Price history unavailable: {e}", icon=":material/history:")

    if over is not None:
        st.error(f"No combination of the products checked fits €{over.budget:.2f}. The cheapest "
                 f"option below is €{-over.remaining:.2f} over. Try raising the budget to at least "
                 f"€{math.ceil(over.total)}, dropping an item, or using a more specific search term.",
                 icon=":material/account_balance_wallet:")
        render_basket(over, pool_by_item, history, "Cheapest possible basket, shipping included.")
    else:
        closest = baskets["closest"]
        descriptions = {
            "closest": "Uses your budget exactly, to the cent." if closest.remaining == 0 else
                       f"The closest any combination gets to your budget (€{closest.remaining:.2f} left). "
                       "An exact match to the cent depends on the live prices available.",
            "cheapest": "Lowest total price, shipping included.",
            "best_rated": "Highest user ratings that fit your budget. Ratings from only a few reviews "
                          "count less than ratings from many.",
            "best_quality": "Best test grades (1.0 = best) that fit your budget, from test reports "
                            "collected by idealo.",
            "fastest": "Earliest date by which everything has arrived; the cheapest such basket.",
        }

        # ---- side-by-side overview cards
        st.subheader("Your baskets")
        for col, (key, b) in zip(st.columns(len(baskets)), baskets.items()):
            rated = [c.avg_rating for c in b.picks if c.avg_rating]
            graded = [c.test_grade for c in b.picks if c.test_grade]
            with col.container(border=True):
                st.markdown(f"{GOAL_ICONS[key]} **{b.title}**")
                st.metric("Total incl. shipping", f"€{b.total:.2f}")
                st.caption(f"€{b.remaining:.2f} left · arrives {_short_day(b.arrives_by)}")
                extras = []
                if rated:
                    extras.append(f":material/star: {sum(rated) / len(rated):.1f}")
                if graded:
                    extras.append(f"grade {sum(graded) / len(graded):.1f}".replace(".", ","))
                st.caption(" · ".join(extras) or "no ratings")
        if "fastest" not in baskets:
            st.info("No fastest-delivery basket: no combination with known delivery dates fits the budget.",
                    icon=":material/local_shipping:")

        tabs = st.tabs([f"{GOAL_ICONS[k]} {b.title}" for k, b in baskets.items()])
        for tab, (key, b) in zip(tabs, baskets.items()):
            with tab:
                render_basket(b, pool_by_item, history, descriptions[key])

    # ---- compact table for the demo
    with st.expander("All candidates compared", icon=":material/table_chart:"):
        in_baskets = {}
        for b in (baskets.values() if baskets else [over]):
            for c in b.picks:
                in_baskets.setdefault(id(c), []).append(b.title)
        rows = [{
            "Image": x.image_url, "Need": x.item, "Rank": x.rank + 1, "Product": x.name,
            "Offer": x.offer_kind, "Shop": x.shop, "Price": x.price, "Shipping": x.shipping,
            "Price incl. shipping": round(x.total, 2), "Arrives by": _day(x.arrives_by),
            "User rating": x.avg_rating, "Reviews": x.review_count, "Test grade": x.test_grade,
            "In baskets": ", ".join(in_baskets.get(id(x), [])),
        } for pool in pools for x in pool]
        euro = st.column_config.NumberColumn(format="€%.2f")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
            "Image": st.column_config.ImageColumn("Image", width="small"),
            "Price": euro, "Shipping": euro, "Price incl. shipping": euro,
            "User rating": st.column_config.NumberColumn(format="%.1f ★"),
        })

    st.caption(f"Live idealo.de data (marketplace DE) fetched at {fetched_at} using {calls} MCP calls. "
               "Shipping is the offer's cheapest shipping option as reported by idealo; “arrives by” is "
               "the latest delivery date the shop gives on idealo. Prices and dates can change; check "
               "the shop before buying. idealo excludes Amazon, eBay and Otto offers. "
               "No checkout: links only.")
