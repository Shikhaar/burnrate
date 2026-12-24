"""OpenAI organization Costs API.

GET /v1/organization/costs — `start_time` in unix seconds, daily buckets, cursor pagination via
`next_page`. `amount.value` is in dollars. Each line item says which model and token type it is for;
charges that aren't for tokens (web search, storage, containers) leave the token type empty.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, time

import httpx

from burnrate.connectors.billing import CACHE_WRITE, CACHED_INPUT, INPUT, OUTPUT, BilledLine

URL = "https://api.openai.com/v1/organization/costs"
TOKEN_TYPES = {"input": INPUT, "input_cached": CACHED_INPUT, "output": OUTPUT}


def fetch_openai_costs(http: httpx.Client, api_key: str, start: date) -> Iterator[BilledLine]:
    params: dict = {
        "start_time": int(datetime.combine(start, time(), UTC).timestamp()),
        "bucket_width": "1d",
        "limit": 31,
        "group_by": "line_item",
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    while True:
        resp = http.get(URL, params=params, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        for bucket in body.get("data", []):
            day = datetime.fromtimestamp(bucket["start_time"], UTC).date()
            for r in bucket.get("results", []):
                raw_type = str(r.get("token_type") or "")
                token_type = CACHE_WRITE if raw_type.startswith("input_cache_write") else TOKEN_TYPES.get(raw_type)
                yield BilledLine(day, r.get("line_item") or "total", float(r["amount"]["value"]),
                                 model=r.get("model"), token_type=token_type)
        if not body.get("has_more"):
            return
        params["page"] = body["next_page"]
