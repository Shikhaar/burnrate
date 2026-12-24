"""GitHub Copilot spend from GitHub's billing reports (enhanced billing platform).

Two reports, both needing a token for an organization owner or billing manager:

- GET /organizations/{org}/settings/billing/usage?year=&month= covers every GitHub product. Only items
  whose `product` is Copilot are kept: seats, premium requests, AI credits. One event per (day, SKU).
- GET /organizations/{org}/settings/billing/ai_credit/usage?year=&month=&day= splits AI credits by model,
  with token counts. Its rows carry no date, so it is read a day at a time. One event per (day, SKU,
  model), and it replaces that day's AI-credit rows from the first report, which has the same money in it.

Everything is stored under provider `github-copilot`, costed at `netAmount` (after included-usage
discounts), with the gross amount and quantity kept in `attributes`.

Only finished UTC days are imported. Events are idempotent per (org, day, SKU[, model]), so a day is
read once it is complete and is not revised afterwards. That includes days imported before the per-model
report was supported: they keep their single AI-credit row (`imported` says which days those are).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import httpx

from burnrate.schemas import MAX_TOKENS, EventIn

URL = "https://api.github.com/organizations/{org}/settings/billing/usage"
AI_CREDIT_URL = "https://api.github.com/organizations/{org}/settings/billing/ai_credit/usage"
ACCEPT = {"Accept": "application/vnd.github+json"}
HEADERS = {**ACCEPT, "X-GitHub-Api-Version": "2022-11-28"}
AI_CREDIT_HEADERS = {**ACCEPT, "X-GitHub-Api-Version": "2026-03-10"}
# Organizations without the per-model report (or a token that can't read it) keep the one-row-a-day total.
UNAVAILABLE = {403, 404}


@dataclass
class ImportedDays:
    """Days whose AI credits are already stored, and in which form, so they are never stored twice."""

    as_total: set[date] = field(default_factory=set)
    by_model: set[date] = field(default_factory=set)


def request_prefix(org: str, by_model: bool = False) -> str:
    return f"{'copilot-ai' if by_model else 'copilot'}:{org.lower()}:"


def _is_ai_credit(sku: str) -> bool:
    return "ai credit" in sku.lower().replace("_", " ")


def _is_copilot(item: dict) -> bool:
    return "copilot" in str(item.get("product", "")).lower()


def _months(start: date, end: date) -> Iterator[tuple[int, int]]:
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def fetch_copilot_events(http: httpx.Client, token: str, org: str, start: date, today: date | None = None,
                         imported: ImportedDays | None = None) -> Iterator[EventIn]:
    today = today or datetime.now(UTC).date()
    imported = imported or ImportedDays()
    auth = {"Authorization": f"Bearer {token}"}
    totals: dict[tuple[date, str], dict] = {}
    for year, month in _months(start, today):
        resp = http.get(URL.format(org=org), params={"year": year, "month": month}, headers={**HEADERS, **auth})
        resp.raise_for_status()
        for item in resp.json().get("usageItems", []):
            if not _is_copilot(item):
                continue
            day = date.fromisoformat(str(item["date"])[:10])
            if day < start or day >= today:
                continue
            _add(totals, (day, str(item.get("sku") or "copilot")), item, float(item.get("quantity") or 0))

    split = set(imported.by_model)
    days = (start + timedelta(days=i) for i in range((today - start).days))
    for day in days:
        if day in imported.as_total or day in imported.by_model:
            continue
        resp = http.get(AI_CREDIT_URL.format(org=org), headers={**AI_CREDIT_HEADERS, **auth},
                        params={"year": day.year, "month": day.month, "day": day.day})
        if resp.status_code in UNAVAILABLE:
            break
        resp.raise_for_status()
        events = _ai_credit_events(org, day, resp.json().get("usageItems", []))
        if events:
            split.add(day)
            yield from events

    for (day, sku), t in sorted(totals.items()):
        if _is_ai_credit(sku) and day in split:
            continue
        yield _event(
            org, day, sku, t, model=sku, request_id=f"{request_prefix(org)}{day.isoformat()}:{sku.lower()}",
            operation="premium_requests" if "premium" in sku.lower()
            else "ai_credits" if _is_ai_credit(sku) else "subscription",
        )


def _ai_credit_events(org: str, day: date, items: list[dict]) -> list[EventIn]:
    totals: dict[tuple[str, str], dict] = {}
    for item in items:
        if not _is_copilot(item):
            continue
        t = _add(totals, (str(item.get("sku") or "copilot ai credits"), str(item.get("model") or "unknown")), item,
                 float(item.get("netQuantity") or 0))
        tokens = t.setdefault("tokens", dict.fromkeys(("input", "cached_input", "cache_write", "output"), 0))
        tokens["input"] += _int(item, "tokenInput") + _int(item, "tokenImageInput")
        tokens["cached_input"] += _int(item, "tokenCacheRead")
        tokens["cache_write"] += _int(item, "tokenCacheWrite")
        tokens["output"] += _int(item, "tokenOutput") + _int(item, "tokenImageOutput")

    out = []
    for (sku, model), t in sorted(totals.items()):
        rid = f"{request_prefix(org, by_model=True)}{day.isoformat()}:{sku.lower()}:{model.lower()}"
        # A big organization's day can exceed what one row holds; spread the tokens over several.
        parts = max(1, *(-(-n // MAX_TOKENS) for n in t["tokens"].values()))
        for i in range(parts):
            usage = {f"{k}_tokens": min(MAX_TOKENS, max(0, n - i * MAX_TOKENS)) for k, n in t["tokens"].items()}
            part = t if i == 0 else {**t, "net": 0.0, "gross": 0.0, "quantity": 0.0}
            out.append(_event(org, day, sku, part, model=model, operation="ai_credits",
                              request_id=rid if i == 0 else f"{rid[:120]}:{i + 1}", **usage))
    return out


def _int(item: dict, key: str) -> int:
    return int(item.get(key) or 0)


def _add(totals: dict, key: tuple, item: dict, quantity: float) -> dict:
    t = totals.setdefault(key, {"net": 0.0, "gross": 0.0, "quantity": 0.0, "unit": item.get("unitType")})
    t["net"] += float(item.get("netAmount") or 0)
    t["gross"] += float(item.get("grossAmount") or 0)
    t["quantity"] += quantity
    return t


def _event(org: str, day: date, sku: str, t: dict, *, model: str, request_id: str, operation: str,
           **usage) -> EventIn:
    return EventIn(
        request_id=request_id[:128],
        timestamp=datetime.combine(day, time(), UTC),
        provider="github-copilot",
        model=model[:120],
        operation=operation,
        project="github-copilot",
        feature="copilot",
        environment="development",
        provider_reported_cost_usd=round(t["net"], 6),
        attributes={"org": org, "sku": sku, "quantity": t["quantity"], "unit_type": t["unit"],
                    "gross_amount_usd": round(t["gross"], 6)},
        **usage,
    )


def imported_days(request_ids: list[str], org: str) -> ImportedDays:
    """Which finished days already have AI-credit rows, read back from the ids of stored events."""
    out = ImportedDays()
    for rid in request_ids:
        for by_model, days in ((False, out.as_total), (True, out.by_model)):
            prefix = request_prefix(org, by_model)
            if rid.startswith(prefix) and (by_model or _is_ai_credit(rid[len(prefix) + 11:])):
                days.add(date.fromisoformat(rid[len(prefix):len(prefix) + 10]))
    return out
