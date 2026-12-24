"""OpenRouter spend, from its activity report. Needs a management key, which can't make model calls; read-only is
enough.

- GET /api/v1/activity gives one row per finished UTC day, model and upstream endpoint, for the last 30 days, with
  tokens, the number of requests and what OpenRouter charged. It has no prompts and no single calls.
- GET /api/v1/keys gives the API keys of one workspace, so /api/v1/workspaces is read first. The report is read once
  per key, so that spend can be split by key: each key's name becomes the project. Whatever is left in the account's
  total (a deleted key, the chat page) goes to project `openrouter`.

Each row is stored as one event under provider `openrouter`, costed at what OpenRouter reports: the credits it took,
plus, for calls made with your own provider key, what that provider charged. So one event stands for many requests;
`attributes.requests` says how many.

Safe to re-run: events are idempotent per (day, endpoint, key). The account-wide remainder is only added to days that
aren't stored yet, because a key deleted since then would show up in it a second time.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, time

import httpx

from burnrate.schemas import MAX_TOKENS, EventIn

URL = "https://openrouter.ai/api/v1"
PREFIX = "openrouter:"
COUNTS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens", "requests")
AMOUNTS = ("usage", "byok_usage_inference")
SMALLEST_USD = 1e-6  # costs are stored to this precision
MAX_PAGES = 1000


def fetch_openrouter_events(http: httpx.Client, key: str, start: date, today: date | None = None,
                            stored: Iterable[date] = ()) -> Iterator[EventIn]:
    today, stored = today or datetime.now(UTC).date(), set(stored)

    def activity(**params) -> dict[tuple[date, str], dict]:
        rows: dict[tuple[date, str], dict] = {}
        for row in _get(http, key, "/activity", params):
            day = date.fromisoformat(str(row["date"])[:10])
            if not start <= day < today:
                continue
            model = str(row.get("model") or row.get("model_permaslug") or "unknown")
            total = rows.setdefault((day, str(row.get("endpoint_id") or model)), {
                "model": model, "upstream": row.get("provider_name"), **dict.fromkeys((*COUNTS, *AMOUNTS), 0)})
            for name in (*COUNTS, *AMOUNTS):
                total[name] += row.get(name) or 0
        return rows

    # Everything is read before anything is stored, so a failure halfway doesn't leave a day looking finished.
    left = activity()
    per_key = [(k, activity(api_key_hash=k["hash"])) for k in _keys(http, key)]
    for k, rows in per_key:
        for (day, endpoint), row in sorted(rows.items()):
            yield from _events(day, endpoint, row, k["hash"][:16], k.get("name") or "openrouter")
            if total := left.get((day, endpoint)):
                for name in (*COUNTS, *AMOUNTS):
                    total[name] -= row[name]
    for (day, endpoint), row in sorted(left.items()):
        if day not in stored and (row["requests"] > 0 or any(row[a] >= SMALLEST_USD for a in AMOUNTS)):
            yield from _events(day, endpoint, {k: max(0, v) if k in (*COUNTS, *AMOUNTS) else v
                                               for k, v in row.items()}, "other", "openrouter")


def _get(http: httpx.Client, key: str, path: str, params: dict, optional: bool = False) -> list[dict]:
    resp = http.get(URL + path, params=params, headers={"Authorization": f"Bearer {key}"})
    if optional and resp.status_code in (403, 404):
        return []
    if resp.status_code in (401, 403):
        raise SystemExit("OpenRouter refused the key. BURNRATE_OPENROUTER_KEY must be a management key "
                         "(openrouter.ai/settings/management-keys), not a normal API key.")
    resp.raise_for_status()
    return resp.json().get("data") or []


def _all(http: httpx.Client, key: str, path: str, id_field: str, params: dict, optional: bool = False) -> dict:
    """Every page of a list, by id."""
    found: dict[str, dict] = {}
    for _ in range(MAX_PAGES):
        page = _get(http, key, path, {**params, "offset": len(found)}, optional)
        new = {x[id_field]: x for x in page if x.get(id_field) and x[id_field] not in found}
        if not new:
            break
        found |= new
    return found


def _keys(http: httpx.Client, key: str) -> list[dict]:
    # A key limited to one workspace may not be allowed to list them; without a workspace it gets its own.
    workspaces = _all(http, key, "/workspaces", "id", {}, optional=True) or {"": {}}
    found: dict[str, dict] = {}
    for workspace in workspaces:
        found |= _all(http, key, "/keys", "hash", {"include_disabled": "true", "include_expired": "true",
                                                   **({"workspace_id": workspace} if workspace else {})})
    return list(found.values())


def _events(day: date, endpoint: str, row: dict, key_id: str, project: str) -> Iterator[EventIn]:
    # Cached tokens are part of the prompt and reasoning tokens part of the answer.
    tokens = {"input_tokens": max(0, row["prompt_tokens"] - row["cached_tokens"]),
              "cached_input_tokens": row["cached_tokens"], "output_tokens": row["completion_tokens"],
              "reasoning_tokens": row["reasoning_tokens"]}
    rid = f"{PREFIX}{day.isoformat()}:{endpoint[:80]}:{key_id}"
    # A big account's day can exceed what one row holds; spread the tokens over several.
    for i in range(max(1, *(-(-n // MAX_TOKENS) for n in tokens.values()))):
        yield EventIn(
            request_id=rid if i == 0 else f"{rid}:{i + 1}",
            timestamp=datetime.combine(day, time(), UTC),
            provider="openrouter",
            model=row["model"][:120],
            operation="daily_total",
            project=project[:100],
            environment="production",
            provider_reported_cost_usd=round(row["usage"] + row["byok_usage_inference"], 6) if i == 0 else 0.0,
            attributes={"requests": row["requests"] if i == 0 else 0, "upstream_provider": row["upstream"],
                        "own_key_cost_usd": round(row["byok_usage_inference"], 6) if i == 0 else 0.0},
            **{k: min(MAX_TOKENS, max(0, n - i * MAX_TOKENS)) for k, n in tokens.items()},
        )
