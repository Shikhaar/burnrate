"""Export usage as FOCUS 1.5 rows (https://focus.finops.org), the FinOps Foundation's open cost format.

FOCUS lets AI spend sit next to cloud and SaaS bills in one tool. A FOCUS "Cost and Usage" file has one
row per charge, so each group of calls becomes up to five rows: uncached input, cache reads, cache
writes (one-hour writes apart, as they cost more) and output, each with its own quantity, unit price and cost.

What the cost columns mean here:
- Burnrate's figure is tokens x the provider's published price. That is what FOCUS calls ListCost (and
  ContractedCost, as no negotiated rates are known).
- BilledCost and EffectiveCost are 0. FOCUS requires that from anyone who isn't the invoice issuer, so
  that this file can be loaded next to the provider's own without counting the money twice. For tools
  that only read those two columns, `estimate_as_billed` fills them with the estimate instead; that
  departs from the standard, so use it only when the provider's own bill isn't loaded as well.

Calls from coding tools that report a cost but no unit price become a single row without SKU columns.
Columns starting with `x_` are Burnrate's own, as FOCUS prescribes for custom columns.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta

from sqlalchemy import BigInteger, cast, func
from sqlalchemy.orm import Session

from burnrate.models import EventCost, PriceEntry, UsageEvent
from burnrate.pricing import MTOK
from burnrate.services.analytics import DIMENSIONS, Window, _as_date, _base, _in

FOCUS_VERSION = "1.5"
CURRENCY = "USD"
PRICING_UNIT = f"{MTOK} Tokens"

COLUMNS = (
    "BilledCost", "BillingAccountId", "BillingAccountName", "BillingCurrency", "BillingPeriodEnd",
    "BillingPeriodStart", "ChargeCategory", "ChargeClass", "ChargeDescription", "ChargeFrequency", "ChargePeriodEnd",
    "ChargePeriodStart", "ConsumedQuantity", "ConsumedUnit", "ContractedCost", "ContractedUnitPrice", "EffectiveCost",
    "HostProviderName", "InvoiceId", "InvoiceIssuerName", "ListCost", "ListUnitPrice", "PricingCategory",
    "PricingCurrency", "PricingQuantity", "PricingUnit", "ServiceCategory", "ServiceName", "ServiceProviderName",
    "ServiceSubcategory", "SkuId", "SkuMeter", "SkuPriceDetails", "SkuPriceId", "Tags",
    "x_CostMethod", "x_RequestCount",
)

# Always exported as tags. Customers and users identify people, so they are added only on request.
TAG_DIMENSIONS = ("project", "feature", "team", "environment")
OPTIONAL_DIMENSIONS = ("customer", "user")

PROVIDER_NAMES = {
    "openai": "OpenAI", "anthropic": "Anthropic", "google": "Google", "mistral": "Mistral AI", "cohere": "Cohere",
    "deepseek": "DeepSeek", "groq": "Groq", "bedrock": "Amazon Web Services", "azure_openai": "Microsoft",
    "cursor": "Cursor", "github-copilot": "GitHub", "chatgpt": "OpenAI", "gemini-code-assist": "Google",
    "openrouter": "OpenRouter",
}
SERVICE_NAMES = {
    "google": "Gemini API", "bedrock": "Amazon Bedrock", "azure_openai": "Azure OpenAI", "cursor": "Cursor",
    "github-copilot": "GitHub Copilot", "chatgpt": "ChatGPT", "gemini-code-assist": "Gemini Code Assist",
    "openrouter": "OpenRouter",
}

# Meter -> (token column, cost column, rate column, TokenDirection, TokenCacheAction).
METERS = {
    "Input Tokens": ("input_tokens", "input_cost_usd", "input_per_mtok", "Input", "Uncached"),
    "Cached Input Tokens": ("cached_input_tokens", "cached_input_cost_usd", "cached_input_per_mtok", "Input", "Read"),
    "Cache Write Tokens": ("cache_write_tokens", "cache_write_cost_usd", "cache_write_per_mtok", "Input", "Write"),
    "Output Tokens": ("output_tokens", "output_cost_usd", "output_per_mtok", "Output", None),
}


def _charges(g, price: PriceEntry) -> Iterator[tuple[str, int, float, float, str, str | None]]:
    """(meter, tokens, cost, price per 1M, direction, cache action) for each kind of token in a group."""
    for meter, (tokens_col, cost_col, rate_col, direction, cache_action) in METERS.items():
        tokens, cost = int(getattr(g, tokens_col)), float(getattr(g, cost_col))
        rate = getattr(price, rate_col)
        rate = price.input_per_mtok if rate is None else rate  # no separate rate: billed as input
        if tokens_col == "cache_write_tokens" and (long := int(g.long_writes)):
            short_cost = (tokens - long) * rate / MTOK
            long_cost = cost - short_cost
            yield f"{meter} (1 Hour)", long, long_cost, round(long_cost / long * MTOK, 6), direction, cache_action
            tokens, cost = tokens - long, short_cost
        if tokens:
            yield meter, tokens, cost, rate, direction, cache_action


def _utc(day: date) -> str:
    return datetime.combine(day, time()).isoformat() + "Z"


def _month(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    return start, (start + timedelta(days=32)).replace(day=1)


def _number(v: float) -> float | int:
    v = round(v, 12)
    return int(v) if v == int(v) else v


def rows(session: Session, w: Window, include: Iterable[str] = (), estimate_as_billed: bool = False) -> Iterator[dict]:
    """FOCUS rows for the window, one set per day, model, price version and set of tags."""
    dims = (*TAG_DIMENSIONS, *(d for d in OPTIONAL_DIMENSIONS if d in set(include)))
    keys = [UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method, EventCost.price_entry_id,
            *(DIMENSIONS[d].label(f"tag_{d}") for d in dims)]
    sums = [func.sum(cast(getattr(UsageEvent, tokens), BigInteger)).label(tokens)
            for tokens, *_ in METERS.values()]
    sums += [func.sum(getattr(EventCost, cost)).label(cost) for _, cost, *_ in METERS.values()]
    sums.append(func.sum(cast(UsageEvent.cache_write_1h_tokens, BigInteger)).label("long_writes"))
    stmt = _in(_base(*keys, *sums, func.count(UsageEvent.id).label("requests"),
                     func.sum(EventCost.total_cost_usd).label("total")), w)
    groups = [UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method, EventCost.price_entry_id,
              *(DIMENSIONS[d] for d in dims)]
    prices = {p.id: p for p in session.query(PriceEntry)}

    for g in session.execute(stmt.group_by(*groups).order_by(*groups)):
        tags = {d: v for d in dims if (v := getattr(g, f"tag_{d}")) is not None}
        shared = _shared_columns(_as_date(g.day), g.provider, tags, g.method)
        price = prices.get(g.price_entry_id)
        if price is None:  # the tool reported a cost, or nobody knows the price: there is no SKU to describe
            row = {**shared, "ChargeDescription": f"{shared['ServiceProviderName']} {g.model}"}
            yield _with_cost(row, float(g.total), estimate_as_billed) | {"x_RequestCount": g.requests}
            continue
        first = True
        for meter, tokens, cost, rate, direction, cache_action in _charges(g, price):
            sku = f"{g.provider}/{g.model}/{re.sub(r'[^a-z0-9]+', '-', meter.lower()).strip('-')}"
            details = {"ModelDeveloper": shared["ServiceProviderName"], "ModelId": g.model, "TokenDirection": direction}
            if cache_action:
                details["TokenCacheAction"] = cache_action
            row = {
                **shared,
                "ChargeDescription": f"{shared['ServiceProviderName']} {g.model} {meter.lower()}",
                "ConsumedQuantity": tokens, "ConsumedUnit": "Tokens",
                "PricingQuantity": _number(tokens / MTOK), "PricingUnit": PRICING_UNIT, "PricingCategory": "Standard",
                "ListUnitPrice": _number(rate), "ContractedUnitPrice": _number(rate),
                "SkuId": sku, "SkuPriceId": sku, "SkuMeter": meter,
                "SkuPriceDetails": json.dumps(details),
                # The calls behind a group are shared by its rows; count them once so the column can be summed.
                "x_RequestCount": g.requests if first else 0,
            }
            first = False
            yield _with_cost(row, cost, estimate_as_billed)


def _shared_columns(day: date, provider: str, tags: dict, method: str) -> dict:
    name = PROVIDER_NAMES.get(provider, provider)
    period_start, period_end = _month(day)
    return {
        # Burnrate doesn't know the account number at the provider, so say whose number this is.
        "BillingAccountId": f"burnrate/{provider}", "BillingAccountName": f"{name} (metered by Burnrate)",
        "BillingCurrency": CURRENCY, "PricingCurrency": CURRENCY,
        "BillingPeriodStart": _utc(period_start), "BillingPeriodEnd": _utc(period_end),
        "ChargePeriodStart": _utc(day), "ChargePeriodEnd": _utc(day + timedelta(days=1)),
        "ChargeCategory": "Usage", "ChargeFrequency": "Usage-Based",
        "ServiceProviderName": name, "InvoiceIssuerName": name, "HostProviderName": name,
        "ServiceCategory": "AI and Machine Learning", "ServiceSubcategory": "Generative AI",
        "ServiceName": SERVICE_NAMES.get(provider, f"{name} API"),
        "Tags": json.dumps(tags, ensure_ascii=False), "x_CostMethod": method,
    }


def _with_cost(row: dict, cost: float, estimate_as_billed: bool) -> dict:
    billed = _number(cost) if estimate_as_billed else 0
    return {**row, "ListCost": _number(cost), "ContractedCost": _number(cost), "BilledCost": billed,
            "EffectiveCost": billed}


def write_csv(out, focus_rows: Iterable[dict]) -> int:
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")  # a missing key is written empty: null
    writer.writeheader()
    n = 0
    for n, row in enumerate(focus_rows, 1):  # noqa: B007
        writer.writerow(row)
    return n


def to_csv(session: Session, w: Window, include: Iterable[str] = (), estimate_as_billed: bool = False) -> str:
    buf = io.StringIO()
    write_csv(buf, rows(session, w, include, estimate_as_billed))
    return buf.getvalue()
