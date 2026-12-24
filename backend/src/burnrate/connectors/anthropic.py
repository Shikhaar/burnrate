"""What Anthropic charged, from the Usage & Cost Analytics API, or the older cost report without it.

GET /v1/organizations/analytics/cost gives daily cost per model, token type and API key. It covers at
most 31 days per request, the last 365 days, and nothing before 2026. Data can take up to 24 hours to
arrive; `data_refreshed_at` says how far it goes, and days that aren't complete by then are left for the
next sync, because half a day's bill against a full day's usage looks like a gap that isn't there.

Keys that can't read analytics fall back to GET /v1/organizations/cost_report, which has daily cost per
description only.

In both, `amount` is a decimal string in the currency's lowest unit (cents for USD), so divide by 100.
Amounts are after negotiated discounts and before credits.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta

import httpx

from burnrate.connectors.billing import CACHE_WRITE, CACHED_INPUT, INPUT, OUTPUT, BilledLine

ANALYTICS_URL = "https://api.anthropic.com/v1/organizations/analytics/cost"
LEGACY_URL = "https://api.anthropic.com/v1/organizations/cost_report"
ANALYTICS_BETA = "analytics-usage-cost-2026-08-24"
ANALYTICS_VERSION = "2026-10-21"
EARLIEST = date(2026, 1, 1)
MAX_AGE_DAYS = 364
MAX_SPAN_DAYS = 31
UNAVAILABLE = {403, 404}
TOKEN_TYPES = {"uncached_input_tokens": INPUT, "cache_read_input_tokens": CACHED_INPUT, "output_tokens": OUTPUT}


class _Unavailable(Exception):
    """This key or organization can't use the analytics API."""


def _headers(api_key: str) -> dict:
    return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}


def _iso(day: date) -> str:
    return datetime.combine(day, time(), UTC).isoformat().replace("+00:00", "Z")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fetch_anthropic_costs(http: httpx.Client, api_key: str, start: date, today: date | None = None
                          ) -> list[BilledLine]:
    today = today or datetime.now(UTC).date()
    begin = max(start, EARLIEST, today - timedelta(days=MAX_AGE_DAYS))
    lines: list[BilledLine] = []
    try:
        while begin < today:
            end = min(begin + timedelta(days=MAX_SPAN_DAYS), today)
            lines += _analytics(http, api_key, begin, end)
            begin = end
    except _Unavailable:  # all or nothing: the two reports itemize the same money differently
        return list(_cost_report(http, api_key, start))
    return lines


def _analytics(http: httpx.Client, api_key: str, start: date, end: date) -> list[BilledLine]:
    params: dict = {
        "starting_at": _iso(start), "ending_at": _iso(end), "time_bucket_width": "1d",
        "order_by": "time", "order": "asc", "limit": 1000,
        "group_by[]": ["model", "api_key_id", "cost_type", "token_type"],
    }
    headers = {**_headers(api_key), "anthropic-version": ANALYTICS_VERSION, "anthropic-beta": ANALYTICS_BETA}
    lines: list[BilledLine] = []
    complete: set[date] = set()
    restarted = False
    while True:
        resp = http.get(ANALYTICS_URL, params=params, headers=headers)
        if resp.status_code in UNAVAILABLE:
            raise _Unavailable
        if resp.status_code == 410 and not restarted:  # the cursor expired as new data came in: start over
            restarted = True
            lines.clear()
            complete.clear()
            params.pop("page", None)
            continue
        resp.raise_for_status()
        body = resp.json()
        refreshed = body.get("data_refreshed_at")
        for row in body.get("data", []):
            if not refreshed or _parse(row["ending_at"]) > _parse(refreshed):
                continue
            line = _line(row)
            complete.add(line.day)
            if line.amount_usd:  # every model comes with a row per token type, used or not
                lines.append(line)
        if not body.get("has_more"):
            # A finished day that cost nothing is a bill of $0, not a missing bill.
            free = complete - {line.day for line in lines}
            return lines + [BilledLine(day, "total", 0.0) for day in sorted(free)]
        params["page"] = body["next_page"]


def _line(row: dict) -> BilledLine:
    group = row.get("group") or {}
    model, key, raw_type = group.get("model"), group.get("api_key_id"), group.get("token_type")
    what = raw_type or group.get("cost_type") or "other"
    token_type = TOKEN_TYPES.get(raw_type or "")
    if token_type is None and str(raw_type).startswith("cache_creation"):
        token_type = CACHE_WRITE  # 5-minute and 1-hour writes are separate rows
    item = f"{model or 'no model'}: {what}" + (f" [{key}]" if key else "")
    return BilledLine(_parse(row["starting_at"]).date(), item[:200], float(row["cost"]["amount"]) / 100,
                      model=model, token_type=token_type, api_key_id=key)


def _cost_report(http: httpx.Client, api_key: str, start: date) -> Iterator[BilledLine]:
    params: dict = {"starting_at": _iso(start), "bucket_width": "1d", "limit": 31, "group_by[]": "description"}
    while True:
        resp = http.get(LEGACY_URL, params=params, headers=_headers(api_key))
        resp.raise_for_status()
        body = resp.json()
        for bucket in body.get("data", []):
            day = _parse(bucket["starting_at"]).date()
            for r in bucket.get("results", []):
                yield BilledLine(day, r.get("description") or "total", float(r["amount"]) / 100)
        if not body.get("has_more"):
            return
        params["page"] = body["next_page"]
