"""Connectors for provider admin APIs. They call only read-only cost and usage endpoints and never
see prompts. The admin keys themselves can manage the provider account; see docs/deploy.md.

- Billing connectors (OpenAI, Anthropic, Google) pull what the provider charged into `BilledCost` for
  reconciliation against Burnrate's token-based estimates.
- Usage connectors (Cursor, GitHub Copilot) pull spend from AI coding tools that apps don't call
  through an SDK, and store it as usage events costed at what the tool charged.
- Gateway connectors (LiteLLM, Langfuse) import calls your apps already log there, so teams using
  them need no Burnrate SDK. Burnrate prices those calls itself and checks them against the bill.
- OpenRouter's activity report gives daily totals per model and API key, at what OpenRouter charged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, time

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from burnrate.config import Settings, get_settings
from burnrate.connectors.anthropic import fetch_anthropic_costs
from burnrate.connectors.billing import BilledLine
from burnrate.connectors.copilot import fetch_copilot_events, imported_days
from burnrate.connectors.cursor import fetch_cursor_events
from burnrate.connectors.google_billing import fetch_google_costs
from burnrate.connectors.langfuse import fetch_langfuse_events, fetch_langfuse_scores
from burnrate.connectors.litellm import fetch_litellm_events
from burnrate.connectors.openai import fetch_openai_costs
from burnrate.connectors.openrouter import PREFIX as OPENROUTER_PREFIX
from burnrate.connectors.openrouter import fetch_openrouter_events
from burnrate.models import BilledCost, UsageEvent
from burnrate.schemas import IngestResult
from burnrate.services.ingest import ingest_events

Fetcher = Callable[[httpx.Client, Settings, date], Iterable[BilledLine]]

# How to fetch each provider's bill, and the settings it needs.
FETCHERS: dict[str, tuple[Fetcher, tuple[str, ...]]] = {
    "openai": (lambda http, s, start: fetch_openai_costs(http, s.openai_admin_key, start), ("openai_admin_key",)),
    "anthropic": (lambda http, s, start: fetch_anthropic_costs(http, s.anthropic_admin_key, start),
                  ("anthropic_admin_key",)),
    "google": (lambda http, s, start: fetch_google_costs(
        http, s.google_billing_table, s.google_billing_credentials,
        [name.strip() for name in s.google_billing_services.split(",") if name.strip()], start,
        s.google_billing_location), ("google_billing_table", "google_billing_credentials")),
}


def billing_configured(provider: str) -> bool:
    return all(getattr(get_settings(), field) for field in FETCHERS[provider][1])


def sync_billing(session: Session, provider: str, start: date, client: httpx.Client | None = None) -> int:
    """Store what `provider` billed per day since `start`. Safe to re-run.

    A day the provider reports replaces everything stored for that day, so a charge that is renamed,
    corrected or split differently is never counted twice. Days it doesn't report are left as they are.
    """
    fetch, fields = FETCHERS[provider]
    if not billing_configured(provider):
        raise SystemExit(f"Set {' and '.join(f'BURNRATE_{f.upper()}' for f in fields)} to sync {provider} billing.")

    today = datetime.now(UTC).date()
    lines: dict[tuple[date, str], BilledLine] = {}
    with client or httpx.Client(timeout=30) as http:
        for line in fetch(http, get_settings(), start):
            if line.day >= today:  # part of a day's bill against its full usage would look like a gap
                continue
            seen = lines.get((line.day, line.line_item))
            lines[(line.day, line.line_item)] = (
                replace(seen, amount_usd=seen.amount_usd + line.amount_usd) if seen else line)

    session.execute(delete(BilledCost).where(BilledCost.provider == provider,
                                             BilledCost.day.in_({day for day, _ in lines})))
    session.add_all(
        BilledCost(provider=provider, day=line.day, line_item=line.line_item, amount_usd=round(line.amount_usd, 6),
                   model=line.model, token_type=line.token_type, api_key_id=line.api_key_id, source="api")
        for line in lines.values()
    )
    session.commit()
    return len(lines)


USAGE_PROVIDERS = ("cursor", "copilot", "openrouter", "litellm", "langfuse")
INGEST_CHUNK = 1000


def sync_usage(session: Session, provider: str, start: date, client: httpx.Client | None = None) -> IngestResult:
    """Import usage events from a coding tool or an LLM gateway. Safe to re-run: events are idempotent."""
    settings = get_settings()
    with client or httpx.Client(timeout=30) as http:
        if provider == "cursor":
            if not settings.cursor_admin_key:
                raise SystemExit("Set BURNRATE_CURSOR_ADMIN_KEY to sync Cursor usage.")
            events = fetch_cursor_events(http, settings.cursor_admin_key, datetime.combine(start, time(), UTC),
                                         datetime.now(UTC))
            source = "cursor"
        elif provider == "copilot":
            if not (settings.github_token and settings.github_org):
                raise SystemExit("Set BURNRATE_GITHUB_TOKEN and BURNRATE_GITHUB_ORG to sync GitHub Copilot spend.")
            stored = session.scalars(select(UsageEvent.request_id).where(
                UsageEvent.provider == "github-copilot", UsageEvent.day >= start, UsageEvent.request_id.is_not(None)))
            events = fetch_copilot_events(http, settings.github_token, settings.github_org, start,
                                          imported=imported_days(list(stored), settings.github_org))
            source = "github"
        elif provider == "openrouter":
            if not settings.openrouter_key:
                raise SystemExit("Set BURNRATE_OPENROUTER_KEY to import OpenRouter spend.")
            stored = session.scalars(select(UsageEvent.day).distinct().where(
                UsageEvent.day >= start, UsageEvent.request_id.startswith(OPENROUTER_PREFIX, autoescape=True)))
            events = fetch_openrouter_events(http, settings.openrouter_key, start, stored=list(stored))
            source = "openrouter"
        elif provider == "litellm":
            if not (settings.litellm_url and settings.litellm_api_key):
                raise SystemExit("Set BURNRATE_LITELLM_URL and BURNRATE_LITELLM_API_KEY to import LiteLLM spend logs.")
            events = fetch_litellm_events(http, settings.litellm_url, settings.litellm_api_key, start)
            source = "litellm"
        elif provider == "langfuse":
            if not (settings.langfuse_public_key and settings.langfuse_secret_key):
                raise SystemExit("Set BURNRATE_LANGFUSE_PUBLIC_KEY and BURNRATE_LANGFUSE_SECRET_KEY "
                                 "(and BURNRATE_LANGFUSE_HOST unless it is Langfuse Cloud EU) "
                                 "to import Langfuse generations.")
            events = fetch_langfuse_events(http, settings.langfuse_host, settings.langfuse_public_key,
                                           settings.langfuse_secret_key, datetime.combine(start, time(), UTC))
            source = "langfuse"
        else:
            raise ValueError(f"unknown usage provider: {provider}")

        total = IngestResult(accepted=0, duplicates=0, rejected=0)
        chunk = []
        for event in events:
            chunk.append(event)
            if len(chunk) >= INGEST_CHUNK:
                total = _add(total, ingest_events(session, chunk, source=source))
                chunk = []
        if chunk:
            total = _add(total, ingest_events(session, chunk, source=source))
    return total


def sync_langfuse_scores(session: Session, start: date, client: httpx.Client | None = None) -> IngestResult:
    """Import Langfuse quality scores for traces, so each trace's cost sits next to how good it was."""
    from burnrate.services.traces import ingest_scores

    s = get_settings()
    with client or httpx.Client(timeout=30) as http:
        scores = list(fetch_langfuse_scores(http, s.langfuse_host, s.langfuse_public_key, s.langfuse_secret_key,
                                            datetime.combine(start, time(), UTC)))
    total = IngestResult(accepted=0, duplicates=0, rejected=0)
    for i in range(0, len(scores), INGEST_CHUNK):
        total = _add(total, ingest_scores(session, scores[i:i + INGEST_CHUNK], source="langfuse",
                                          id_prefix="langfuse:"))
    return total


def _add(a: IngestResult, b: IngestResult) -> IngestResult:
    return IngestResult(accepted=a.accepted + b.accepted, duplicates=a.duplicates + b.duplicates,
                        rejected=a.rejected + b.rejected)
