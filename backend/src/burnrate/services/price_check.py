"""Compare Burnrate's price list with genai-prices, Pydantic's community-maintained data set (MIT).

This only reports differences for someone to look into. Neither list is always right, and the
provider's own pricing page settles it, so nothing here changes a price.
"""

from __future__ import annotations

from datetime import date

import httpx

from burnrate.models import PriceEntry
from burnrate.pricing import PriceBook

DATA_URL = "https://raw.githubusercontent.com/pydantic/genai-prices/main/prices/data_slim.json"
FIELDS = {"input": "input_mtok", "output": "output_mtok", "cached input": "cache_read_mtok",
          "cache write": "cache_write_mtok"}


def fetch(client: httpx.Client | None = None) -> list[dict]:
    with client or httpx.Client(timeout=30, follow_redirects=True) as http:
        resp = http.get(DATA_URL)
        resp.raise_for_status()
        return resp.json()


def _base(value) -> float | None:
    """Long-prompt tiers aren't modelled in Burnrate, so compare the base rate."""
    if isinstance(value, dict):
        value = value.get("base")
    return None if value is None else float(value)


def _prices_on(prices: dict | list, day: date) -> dict:
    """The price set in force on `day`. Later list entries win; time-of-day discounts are left out."""
    if isinstance(prices, dict):
        return prices
    current: dict = {}
    for p in prices:
        constraint = p.get("constraint") or {}
        starts = constraint.get("start_date")
        if (constraint and not starts) or (starts and date.fromisoformat(starts) > day):
            continue
        current = p["prices"]
    return current


def compare(entries: list[PriceEntry], theirs: list[dict], day: date) -> dict:
    """Differences per model known to both lists (matched on the exact id), for prices in force on `day`."""
    book = PriceBook(entries)
    ours = {(e.provider, e.model) for e in entries}
    known = {(p["id"], m["id"]): m["prices"] for p in theirs for m in p.get("models", [])}
    differences = []
    for provider, model in sorted(ours & known.keys()):
        price = book.resolve(provider, model, day)
        other = _prices_on(known[(provider, model)], day)
        mine = {"input": price.input_per_mtok, "output": price.output_per_mtok,
                "cached input": price.cached_input_per_mtok, "cache write": price.cache_write_per_mtok}
        for label, key in FIELDS.items():
            a, b = mine[label], _base(other.get(key))
            # A rate only one list has isn't a disagreement about the price.
            if a is not None and b is not None and abs(a - b) > 1e-9:
                differences.append({"provider": provider, "model": model, "rate": label, "burnrate": a,
                                    "genai_prices": b})
    return {"compared": len(ours & known.keys()), "unmatched": len(ours - known.keys()),
            "differences": differences}
