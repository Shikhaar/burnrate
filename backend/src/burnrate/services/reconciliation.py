"""Estimated (token x price) vs billed (provider invoice/cost API) reconciliation."""

from collections import defaultdict
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from burnrate.models import BilledCost, EventCost, UsageEvent
from burnrate.otel import SUBSCRIPTION_PROVIDERS
from burnrate.pricing import PriceBook
from burnrate.services.analytics import COST, Window, _as_date, _base, _in

# Deltas inside this band are normal (rounding, billing-day boundaries, unlogged retries).
TOLERANCE_PCT = 2.0
# Usage connectors store what these services charged as the event cost, and coding agents signed in with a
# subscription have no per-token bill, so there is no estimate to check.
BILLED_AT_SOURCE = {"cursor", "github-copilot", "openrouter", *SUBSCRIPTION_PROVIDERS}
MAX_DETAIL_ROWS = 20


def listed_name(book: PriceBook, provider: str, model: str, day: date) -> str:
    """Dated snapshots and previews go by the name on the price list, so bill and usage line up."""
    price = book.resolve(provider, model, day) or book.resolve(provider, f"{model}-preview", day)
    return price.model if price else model


def reconcile(session: Session, days: int) -> dict:
    w = Window.last(days)
    est_rows = session.execute(
        _in(_base(UsageEvent.day, UsageEvent.provider, COST), w).group_by(UsageEvent.day, UsageEvent.provider)
    ).all()
    billed_rows = session.execute(
        select(BilledCost.day, BilledCost.provider, func.sum(BilledCost.amount_usd))
        .where(BilledCost.day >= w.start, BilledCost.day <= w.end)
        .group_by(BilledCost.day, BilledCost.provider)
    ).all()

    cells: dict[tuple, dict] = {}
    for d, p, c in est_rows:
        if p in BILLED_AT_SOURCE:
            continue
        cells.setdefault((_as_date(d), p), {"estimated_usd": 0.0, "billed_usd": None})["estimated_usd"] = float(c)
    for d, p, c in billed_rows:
        cells.setdefault((_as_date(d), p), {"estimated_usd": 0.0, "billed_usd": None})["billed_usd"] = float(c)

    per_provider: dict[str, dict] = {}
    for (_, p), v in cells.items():
        agg = per_provider.setdefault(p, {"estimated_usd": 0.0, "billed_usd": 0.0, "has_billing": False})
        if v["billed_usd"] is not None:
            # Compare like with like: only days the provider has billed.
            agg["estimated_usd"] += v["estimated_usd"]
            agg["billed_usd"] += v["billed_usd"]
            agg["has_billing"] = True

    details = _details(session, w)
    items = []
    for p, agg in sorted(per_provider.items(), key=lambda kv: -kv[1]["billed_usd"]):
        if not agg["has_billing"]:
            items.append({"provider": p, "estimated_usd": None, "billed_usd": None, "delta_usd": None,
                          "delta_pct": None, "status": "no_billing_data", "detail": None})
            continue
        delta = agg["billed_usd"] - agg["estimated_usd"]
        pct = delta / agg["estimated_usd"] * 100 if agg["estimated_usd"] else None
        items.append(
            {
                "provider": p,
                "estimated_usd": round(agg["estimated_usd"], 2),
                "billed_usd": round(agg["billed_usd"], 2),
                "delta_usd": round(delta, 2),
                "delta_pct": round(pct, 2) if pct is not None else None,
                "status": "ok" if pct is not None and abs(pct) <= TOLERANCE_PCT else "investigate",
                "detail": details.get(p),
            }
        )

    return {
        "tolerance_pct": TOLERANCE_PCT,
        "items": items,
        "daily": [
            {"date": d.isoformat(), "provider": p, "estimated_usd": round(v["estimated_usd"], 4),
             "billed_usd": round(v["billed_usd"], 4) if v["billed_usd"] is not None else None}
            for (d, p), v in sorted(cells.items())
        ],
    }


def _details(session: Session, w: Window) -> dict[str, dict]:
    """Where each provider's gap comes from: estimate and bill per model and per token type.

    Only covers days whose bill names the models, and only those days' estimates, so a gap here is
    never just a day that one side is missing. Charges that aren't for tokens (web search, storage,
    grounding) have no estimate; they are listed on their own because they often are the gap.
    """
    bills = session.execute(
        select(BilledCost.provider, BilledCost.day, BilledCost.model, BilledCost.token_type, BilledCost.api_key_id,
               BilledCost.line_item, BilledCost.amount_usd)
        .where(BilledCost.day >= w.start, BilledCost.day <= w.end)
    ).all()
    itemized: dict[str, set[date]] = {}
    for b in bills:
        if b.model:
            itemized.setdefault(b.provider, set()).add(_as_date(b.day))
    if not itemized:
        return {}

    book = PriceBook.from_session(session)

    def pair() -> dict[str, float]:
        return {"estimated_usd": 0.0, "billed_usd": 0.0}

    models: dict[str, dict] = defaultdict(lambda: defaultdict(pair))
    types: dict[str, dict] = defaultdict(lambda: defaultdict(pair))
    other: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    keys: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    for b in bills:
        p, day = b.provider, _as_date(b.day)
        if day not in itemized.get(p, ()):
            continue
        if b.token_type:
            models[p][listed_name(book, p, b.model, day) if b.model else "(not named)"]["billed_usd"] += b.amount_usd
            types[p][b.token_type]["billed_usd"] += b.amount_usd
        else:
            other[p][b.line_item.split(" [")[0]] += b.amount_usd
        if b.api_key_id:
            keys[p][b.api_key_id] += b.amount_usd

    parts = {"input": EventCost.input_cost_usd, "cached_input": EventCost.cached_input_cost_usd,
             "cache_write": EventCost.cache_write_cost_usd, "output": EventCost.output_cost_usd}
    estimates = session.execute(
        _in(_base(UsageEvent.provider, UsageEvent.day, UsageEvent.model, COST.label("total"),
                  *(func.coalesce(func.sum(col), 0.0).label(k) for k, col in parts.items())), w)
        .where(UsageEvent.provider.in_(itemized)).group_by(UsageEvent.provider, UsageEvent.day, UsageEvent.model)
    ).all()
    for e in estimates:
        p, day = e.provider, _as_date(e.day)
        if day not in itemized[p]:
            continue
        models[p][listed_name(book, p, e.model, day)]["estimated_usd"] += float(e.total)
        split = {k: float(getattr(e, k)) for k in parts}
        # A cost the client reported itself comes as one amount.
        split["not_split"] = float(e.total) - sum(split.values())
        for token_type, cost in split.items():
            if abs(cost) >= 1e-9:
                types[p][token_type]["estimated_usd"] += cost

    def compared(rows: dict[str, dict], key: str) -> list[dict]:
        # Adding 0.0 turns a rounded "-0.0" into 0.
        out = [{key: k, "estimated_usd": round(v["estimated_usd"], 2), "billed_usd": round(v["billed_usd"], 2),
                "delta_usd": round(v["billed_usd"] - v["estimated_usd"], 2) + 0.0} for k, v in rows.items()]
        out = [r for r in out if r["estimated_usd"] or r["billed_usd"]]
        return sorted(out, key=lambda r: -abs(r["delta_usd"]))[:MAX_DETAIL_ROWS]

    def listed(rows: dict[str, float], key: str) -> list[dict]:
        top = sorted(rows.items(), key=lambda kv: -abs(kv[1]))[:MAX_DETAIL_ROWS]
        return [{key: k, "billed_usd": round(v, 2)} for k, v in top if round(v, 2)]

    return {p: {"days": len(days), "models": compared(models[p], "model"),
                "token_types": compared(types[p], "token_type"),
                "other_charges_usd": round(sum(other[p].values()), 2),
                "other_charges": listed(other[p], "name"), "api_keys": listed(keys[p], "api_key_id")}
            for p, days in itemized.items()}
