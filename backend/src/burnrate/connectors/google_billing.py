"""What Google charged for Gemini, from the Cloud Billing export to BigQuery.

Google has no cost API: the bill is a BigQuery table you switch on under Billing > Billing export
("Standard usage cost"), called `gcp_billing_export_v1_<BILLING_ACCOUNT_ID>`. This runs one read-only
query on it, signed in as a service account that needs BigQuery Data Viewer on the dataset and BigQuery
Job User on its own project.

Amounts are in USD, before tax, and after every discount except promotional credits, which are a way of
paying rather than a lower price. Charges can arrive a day late, so the last two days wait for a later sync.

Google doesn't give the model or token type as fields. They are read from the SKU name ("Gemini 3.5 Flash
Global Text Input Caching"); a name that doesn't fit still counts in the total, without the detail.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from burnrate.connectors.billing import CACHE_WRITE, CACHED_INPUT, INPUT, OUTPUT, BilledLine

TOKEN_URL = "https://oauth2.googleapis.com/token"
BIGQUERY_URL = "https://bigquery.googleapis.com/bigquery/v2/projects"
SCOPE = "https://www.googleapis.com/auth/bigquery.readonly"
SETTLE_DAYS = 1  # besides today
MAX_BYTES_BILLED = 20 * 1024**3  # a query that would read more fails without being charged
MAX_WAIT_S = 300
TABLE = re.compile(r"[a-z][a-z0-9.:-]{4,}\.\w+\.[\w-]+")

# Vertex AI also bills training, notebooks and endpoints, which are nothing to do with model calls.
QUERY = """
SELECT
  CAST(DATE(usage_start_time) AS STRING) AS day,
  service.description AS service,
  sku.description AS sku,
  CAST(SUM((cost + IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c
                           WHERE IFNULL(c.type, '') != 'PROMOTION'), 0))
           / IFNULL(NULLIF(currency_conversion_rate, 0), 1)) AS STRING) AS usd
FROM `{table}`
WHERE _PARTITIONTIME >= TIMESTAMP(@start)
  AND usage_start_time >= TIMESTAMP(@start) AND usage_start_time < TIMESTAMP(@end)
  AND service.description IN UNNEST(@services)
  AND cost_type != 'tax'
  AND (service.description != 'Vertex AI'
       OR REGEXP_CONTAINS(LOWER(sku.description), r'gemini|embedding|grounding|provisioned throughput'))
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
"""


class GoogleBillingError(RuntimeError):
    pass


def fetch_google_costs(http: httpx.Client, table: str, credentials_file: str, services: list[str], start: date,
                       location: str = "", today: date | None = None) -> Iterator[BilledLine]:
    if not TABLE.fullmatch(table):
        raise GoogleBillingError("BURNRATE_GOOGLE_BILLING_TABLE should look like "
                                 "my-project.billing.gcp_billing_export_v1_0123AB_4567CD_89EF01")
    end = (today or datetime.now(UTC).date()) - timedelta(days=SETTLE_DAYS)
    if start >= end:
        return
    account = _load_account(credentials_file)
    headers = {"Authorization": f"Bearer {_access_token(http, account)}"}
    for day, service, sku, usd in _query(http, headers, account["project_id"], table, services, start, end, location):
        model, token_type = parse_sku(sku)
        yield BilledLine(date.fromisoformat(day), f"{service}: {sku}"[:200], float(usd), model, token_type)


# ---- SKU names -------------------------------------------------------------------------------------------
_MODEL = re.compile(r"\bgemini (helium|titanium|[\d.]+ [a-z]+(?: lite)?)\b(.*)")
# "Gemini 3.1 Flash Image Global Text Input" is the image model; "Gemini 2.5 Flash Image Input" is
# Gemini 2.5 Flash reading an image.
_VARIANT = re.compile(r" (?!image (?:input|output|cached|caching))(image|live|tuned|cyber|tts|transcribe)\b")


def parse_sku(sku: str) -> tuple[str | None, str | None]:
    """(model, token type) for a Gemini token SKU; (None, None) for anything else."""
    name = sku.lower()
    found = _MODEL.search(name)
    if not found or name.startswith("codemender") or "storage" in name:
        return None, None
    if "cach" in name:
        token_type = CACHE_WRITE if re.search(r"\b(write|creation)", name) else CACHED_INPUT
    elif "output" in name:
        token_type = OUTPUT
    elif "input" in name:
        token_type = INPUT
    else:
        return None, None
    if "3.1 pro /" in name:  # one SKU covers Gemini 3 Pro, 3.1 Pro and 3 Pro Image
        return "gemini-3.1-pro", token_type
    model = "gemini-" + found[1].replace(" ", "-")
    variant = _VARIANT.match(found[2])
    return (f"{model}-{variant[1]}" if variant else model), token_type


# ---- BigQuery --------------------------------------------------------------------------------------------
def _load_account(path: str) -> dict:
    try:
        account = json.loads(Path(path).expanduser().read_text())
        if account["type"] == "service_account" and account["client_email"] and account["private_key"]:
            return {**account, "project_id": account["project_id"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise GoogleBillingError("BURNRATE_GOOGLE_BILLING_CREDENTIALS should be the path to a service account's JSON key.")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _access_token(http: httpx.Client, account: dict) -> str:
    now = int(time.time())
    claims = {"iss": account["client_email"], "scope": SCOPE, "aud": TOKEN_URL, "iat": now, "exp": now + 3600}
    unsigned = ".".join(_b64(json.dumps(part).encode()) for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
    signature = key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
    resp = http.post(TOKEN_URL, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                      "assertion": f"{unsigned}.{_b64(signature)}"})
    if resp.status_code != 200:
        raise GoogleBillingError(f"Google refused the service account key (HTTP {resp.status_code}). "
                                 "Is the key still active?")
    return resp.json()["access_token"]


def _query(http: httpx.Client, headers: dict, project: str, table: str, services: list[str], start: date, end: date,
           location: str) -> Iterator[list[str]]:
    def param(name: str, value: str) -> dict:
        return {"name": name, "parameterType": {"type": "STRING"}, "parameterValue": {"value": value}}

    body = {
        "query": QUERY.format(table=table), "useLegacySql": False, "parameterMode": "NAMED",
        "queryParameters": [
            param("start", start.isoformat()), param("end", end.isoformat()),
            {"name": "services", "parameterType": {"type": "ARRAY", "arrayType": {"type": "STRING"}},
             "parameterValue": {"arrayValues": [{"value": s} for s in services]}},
        ],
        "maximumBytesBilled": str(MAX_BYTES_BILLED), "maxResults": 10_000, "timeoutMs": 20_000,
        **({"location": location} if location else {}),
    }
    page = _json(http.post(f"{BIGQUERY_URL}/{project}/queries", json=body, headers=headers))
    deadline = time.monotonic() + MAX_WAIT_S
    while True:
        if page.get("jobComplete"):
            for row in page.get("rows", []):
                yield [cell["v"] for cell in row["f"]]
            if not page.get("pageToken"):
                return
        elif time.monotonic() > deadline:
            raise GoogleBillingError(f"BigQuery hadn't finished after {MAX_WAIT_S} seconds. Try fewer --days.")
        job = page["jobReference"]
        params = {"maxResults": 10_000, "timeoutMs": 20_000,
                  **({"location": job["location"]} if job.get("location") else {}),
                  **({"pageToken": page["pageToken"]} if page.get("pageToken") else {})}
        page = _json(http.get(f"{BIGQUERY_URL}/{job['projectId']}/queries/{job['jobId']}", params=params,
                              headers=headers))


def _json(resp: httpx.Response) -> dict:
    if resp.status_code >= 400:
        try:
            reason = resp.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = f"HTTP {resp.status_code}"
        raise GoogleBillingError(f"BigQuery: {reason}")
    return resp.json()
