"""Deterministic demo dataset: 90 days of multi-provider LLM traffic for a fictional SaaS company.

Includes realistic patterns the product should surface: weekday seasonality, steady growth, an
agent retry loop (recent spike), heavy uncached prompts, a frontier model on trivial traffic, and a
provider bill that drifts from the estimate. Two more stories have a known answer: prompt caching was
switched on for ticket triage a few weeks ago (did it save money?), and one model was billed at another
model's rate for a few days (does the billing check find it?).

The support agent's and RAG search's calls are grouped into traces (one ticket, one question), with
quality scores, so the Traces page has real runs to show: including the retry loop, which shows up as
the same triage step repeated three or four times per ticket.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.orm import Session

from burnrate.models import BilledCost, Budget, EventCost, SavingsAction, TraceScore, UsageEvent
from burnrate.pricing import MTOK, PriceBook, compute_cost


@dataclass
class Workload:
    project: str
    feature: str
    team: str
    provider: str
    model: str
    daily_requests: int
    avg_input: int
    avg_output: int
    cache_ratio: float = 0.0
    error_rate: float = 0.01
    operation: str = "chat"
    latency_ms: int = 1500
    reasoning_share: float = 0.0
    environment: str | None = None  # fixed environment (otherwise ~6% staging)


WORKLOADS = [
    Workload("support-agent", "ticket-triage", "cx-platform", "anthropic", "claude-sonnet-4-5", 70, 18_000, 900,
             cache_ratio=0.55, error_rate=0.02, latency_ms=4200),
    Workload("support-agent", "reply-drafting", "cx-platform", "openai", "gpt-5", 55, 6_500, 700,
             cache_ratio=0.3, latency_ms=3800, reasoning_share=0.35),
    Workload("support-agent", "sentiment-tagging", "cx-platform", "anthropic", "claude-opus-4-5", 60, 900, 60,
             latency_ms=1400),
    Workload("rag-search", "answer-synthesis", "search", "openai", "gpt-4.1", 80, 12_000, 600,
             cache_ratio=0.02, latency_ms=2600),
    Workload("rag-search", "query-embedding", "search", "openai", "text-embedding-3-large", 120, 1_200, 0,
             operation="embeddings", latency_ms=180, error_rate=0.002),
    Workload("rag-search", "reranking", "search", "google", "gemini-2.5-flash", 70, 6_000, 120, latency_ms=900),
    Workload("internal-copilot", "code-review", "platform", "anthropic", "claude-opus-4-5", 18, 28_000, 2_400,
             cache_ratio=0.4, latency_ms=9000),
    Workload("internal-copilot", "sql-assistant", "data", "google", "gemini-2.5-pro", 30, 9_000, 800,
             latency_ms=5200, reasoning_share=0.4),
    Workload("content-studio", "blog-generation", "growth", "openai", "gpt-5", 14, 3_000, 3_500,
             latency_ms=21000, reasoning_share=0.3),
    Workload("content-studio", "image-captions", "growth", "google", "gemini-2.5-flash-lite", 60, 1_500, 120,
             latency_ms=700),
    Workload("data-extraction", "invoice-parsing", "finance-ops", "anthropic", "claude-haiku-4-5", 90, 4_000, 500,
             error_rate=0.03, latency_ms=2100),
    # Coding agents (Claude Code telemetry), attributed per engineer.
    Workload("claude-code", "claude-code:main", "platform", "anthropic", "claude-opus-4-5", 55, 42_000, 1_400,
             cache_ratio=0.85, error_rate=0.01, operation="coding_agent", latency_ms=12000, environment="development"),
    Workload("claude-code", "claude-code:auxiliary", "platform", "anthropic", "claude-haiku-4-5", 40, 3_000, 150,
             operation="coding_agent", latency_ms=900, environment="development"),
    Workload("data-extraction", "contract-review", "finance-ops", "openai", "o3", 8, 22_000, 3_000,
             latency_ms=34000, reasoning_share=0.6),
]

CUSTOMERS = ["acme-corp", "globex", "initech", "umbrella", "hooli", "stark-ind", "wayne-ent", "soylent",
             "cyberdyne", "tyrell"]
CUSTOMER_WEIGHTS = [30, 18, 12, 10, 8, 7, 6, 4, 3, 2]
ENGINEERS = ["priya@example.dev", "marco@example.dev", "aisha@example.dev", "chen@example.dev",
             "sam@example.dev", "lena@example.dev", "omar@example.dev", "julia@example.dev"]
ENGINEER_WEIGHTS = [26, 18, 14, 12, 10, 8, 7, 5]
CUSTOMER_FACING = {"support-agent", "rag-search", "data-extraction"}
BILLING_DRIFT = {"openai": 1.011, "anthropic": 1.004, "google": 1.047}
# Google's gap in the demo is searches, which are billed per query and invisible in token counts.
NOT_FOR_TOKENS = {"google": "Vertex AI: Grounding with Google Search"}

# Days (ago) on which claude-haiku-4-5 was billed at claude-sonnet-4-5's price, three times its own.
WRONG_RATE_DAYS = range(9, 13)
WRONG_RATE_MODEL, WRONG_RATE = "claude-haiku-4-5", 3.0
# Ticket triage ran without prompt caching until this many days ago.
CACHING_SINCE = 24
CACHING_FEATURE = "ticket-triage"

DEMO_BUDGETS = [
    ("Company AI spend", None, None, 3_400.0, 0.8),
    ("Support agent", "project", "support-agent", 780.0, 0.8),
    ("Search team", "team", "search", 380.0, 0.85),
    ("Growth experiments", "team", "growth", 150.0, 0.75),
]


def _multiplier(w: Workload, day: date, days_ago: int) -> float:
    m = 1.0 + 0.004 * (90 - days_ago)  # ~40% growth across the window
    if day.weekday() >= 5 and w.team not in {"cx-platform"}:
        m *= 0.45
    if w.feature == "ticket-triage" and days_ago <= 2:
        m *= 3.4  # agent retry loop shipped 3 days ago
    if w.feature == "blog-generation" and days_ago in (11, 12):
        m *= 6.0  # bulk campaign job run against the frontier model
    return m


# Each trace is one unit of work. Steps run in this order; `anchor` sets how many traces a day has (one
# per anchor call), and the other steps' calls are dealt out across those traces in turn.
TRACE_SHAPES = {
    "support-agent": {"anchor": "reply-drafting", "order": ["ticket-triage", "sentiment-tagging", "reply-drafting"],
                      "scores": {"resolved": "bool", "helpfulness": 0.82}},
    "rag-search": {"anchor": "answer-synthesis", "order": ["query-embedding", "reranking", "answer-synthesis"],
                   "scores": {"answer_relevance": 0.78}},
}
SCORED_SHARE = 0.6  # like real evals, only some traces get scored


def _build_traces(events: list[dict], seed: int, now: datetime) -> list[dict]:
    """Group the support agent's and RAG search's calls into traces, re-timing each trace's steps to run one
    after another within the same day. Costs and daily totals don't change. Returns the trace scores."""
    rng = random.Random(seed + 101)  # separate stream, so the rest of the dataset stays as it was
    by_day: dict[tuple, dict[str, list[dict]]] = {}
    for ev in events:
        if ev["project"] in TRACE_SHAPES:
            by_day.setdefault((ev["project"], ev["day"]), {}).setdefault(ev["feature"], []).append(ev)

    scores = []
    for (project, day), by_feature in sorted(by_day.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        shape = TRACE_SHAPES[project]
        anchors = sorted(by_feature.get(shape["anchor"], []), key=lambda e: e["timestamp"])
        if not anchors:
            continue
        traces = [{shape["anchor"]: [a]} for a in anchors]
        for feature in shape["order"]:
            if feature == shape["anchor"]:
                continue
            for i, ev in enumerate(by_feature.get(feature, [])):
                traces[i % len(traces)].setdefault(feature, []).append(ev)

        day_end = min(datetime.combine(day, time(23, 59, 59), UTC), now)
        for t in traces:
            steps = [ev for feature in shape["order"] for ev in t.get(feature, [])]
            if len(steps) < 2:
                continue  # a lone call isn't a run worth tracing
            anchor = t[shape["anchor"]][0]
            trace_id = uuid.UUID(int=rng.getrandbits(128)).hex
            gaps = [rng.randint(40, 400) for _ in steps]
            total_ms = sum((ev["latency_ms"] or 0) + g for ev, g in zip(steps, gaps, strict=True))
            start = min(anchor["timestamp"], day_end - timedelta(milliseconds=total_ms))
            start = max(start, datetime.combine(day, time(), UTC))
            at = start
            for ev, gap in zip(steps, gaps, strict=True):
                ev["timestamp"] = ev["ingested_at"] = at
                ev["trace_id"] = trace_id
                ev["customer_id"] = anchor["customer_id"]
                at += timedelta(milliseconds=(ev["latency_ms"] or 0) + gap)

            if rng.random() > SCORED_SHARE:
                continue
            retries = len(t.get("ticket-triage", [])) - 1
            failed = any(ev["status"] != "success" for ev in steps)
            for name, kind in shape["scores"].items():
                if kind == "bool":
                    p_good = 0.82 - 0.12 * max(0, retries) - (0.4 if failed else 0)
                    value = 1.0 if rng.random() < max(0.05, p_good) else 0.0
                    data_type = "BOOLEAN"
                else:
                    value = round(min(1.0, max(0.0, rng.gauss(kind - (0.25 if failed else 0), 0.12))), 2)
                    data_type = "NUMERIC"
                scores.append({"external_id": f"demo:{trace_id}:{name}", "trace_id": trace_id, "name": name,
                               "data_type": data_type, "value": value, "label": None, "source": "demo",
                               "timestamp": at})
    return scores


def _caching_action(events: list[dict], book: PriceBook, end: date) -> SavingsAction:
    """The tip as Burnrate would have worded and estimated it on the day caching was switched on."""
    from burnrate.services.insights import ASSUMED_CACHEABLE_SHARE

    applied = end - timedelta(days=CACHING_SINCE)
    before = [e for e in events if e["feature"] == CACHING_FEATURE and e["status"] == "success"
              and applied - timedelta(days=30) <= e["day"] < applied]
    w = next(w for w in WORKLOADS if w.feature == CACHING_FEATURE)
    price = book.resolve(w.provider, w.model, applied)
    saved = sum(e["input_tokens"] for e in before) * ASSUMED_CACHEABLE_SHARE * (price.input_per_mtok
                                                                                - price.cached_rate) / MTOK
    scope = f"{w.project}/{w.feature}"
    return SavingsAction(
        insight_id=f"cache:{w.provider}:{w.model}:{scope}", kind="prompt_caching", project=w.project,
        feature=w.feature, title=f"Enable prompt caching for {scope}", applied_on=applied,
        estimated_monthly_savings_usd=round(saved, 2), created_by="demo")


def _demo_bills(billed: dict, rng: random.Random, now: datetime) -> list[dict]:
    """Itemized the way the providers' own billing APIs report it."""
    wrong_rate = {now.date() - timedelta(days=n) for n in WRONG_RATE_DAYS}
    rows = []
    for (provider, day), lines in billed.items():
        drift, noise = BILLING_DRIFT.get(provider, 1.0), rng.uniform(0.995, 1.005)
        extra = NOT_FOR_TOKENS.get(provider)
        row = {"provider": provider, "day": day, "source": "demo", "synced_at": now}
        rows += [{**row, "line_item": f"{model}: {token_type}" + (f" [{key_id}]" if key_id else ""),
                  "amount_usd": round(cost * noise * (1.0 if extra else drift)
                                      * (WRONG_RATE if model == WRONG_RATE_MODEL and day in wrong_rate else 1.0), 6),
                  "model": model,
                  "token_type": token_type, "api_key_id": key_id}
                 for (model, token_type, key_id), cost in lines.items()]
        if extra:
            rows.append({**row, "line_item": extra, "model": None, "token_type": None, "api_key_id": None,
                         "amount_usd": round(sum(lines.values()) * noise * (drift - 1), 6)})
    return rows


def generate(session: Session, days: int = 90, seed: int = 7, reset: bool = True, scale: float = 4.0) -> dict:
    rng = random.Random(seed)
    if reset:
        for model in (EventCost, UsageEvent, BilledCost, Budget, TraceScore, SavingsAction):
            session.execute(delete(model))
        session.commit()

    book = PriceBook.from_session(session)
    next_id = (session.scalar(select(func.max(UsageEvent.id))) or 0) + 1
    now = datetime.now(UTC)
    end = now.date()
    events, costs = [], []
    billed: dict[tuple[str, date], dict[tuple[str, str, str | None], float]] = {}
    show_caching = reset and days >= CACHING_SINCE + 14  # needs enough history on both sides to compare

    for days_ago in range(days - 1, -1, -1):
        day = end - timedelta(days=days_ago)
        for w in WORKLOADS:
            base = w.daily_requests * scale
            uncached = show_caching and w.feature == CACHING_FEATURE and days_ago > CACHING_SINCE
            n = max(0, int(rng.gauss(base, base * 0.12) * _multiplier(w, day, days_ago)))
            for _ in range(n):
                ts = datetime.combine(day, time(), UTC) + timedelta(seconds=rng.randint(0, 86_399))
                if ts > now:
                    continue
                prompt = max(50, int(rng.lognormvariate(0, 0.45) * w.avg_input))
                cached = int(prompt * w.cache_ratio * rng.uniform(0.7, 1.0))
                if uncached:
                    cached = 0
                output = max(0, int(rng.lognormvariate(0, 0.5) * w.avg_output)) if w.avg_output else 0
                failed = rng.random() < w.error_rate
                if failed:
                    output = int(output * rng.uniform(0, 0.3))
                ev = {
                    "id": next_id,
                    "request_id": f"demo_{uuid.UUID(int=rng.getrandbits(128)).hex[:24]}",
                    "timestamp": ts,
                    "day": day,
                    "provider": w.provider,
                    "model": w.model,
                    "operation": w.operation,
                    "project": w.project,
                    "feature": w.feature,
                    "team": w.team,
                    "environment": w.environment or ("staging" if rng.random() < 0.06 else "production"),
                    "customer_id": rng.choices(CUSTOMERS, CUSTOMER_WEIGHTS)[0]
                    if w.project in CUSTOMER_FACING else None,
                    "user_id": rng.choices(ENGINEERS, ENGINEER_WEIGHTS)[0] if w.project == "claude-code" else None,
                    "trace_id": None,
                    "input_tokens": prompt - cached,
                    "cached_input_tokens": cached,
                    "cache_write_tokens": int(cached * 0.08) if w.provider == "anthropic" and cached else 0,
                    "cache_write_1h_tokens": 0,
                    "output_tokens": output,
                    "reasoning_tokens": int(output * w.reasoning_share),
                    "latency_ms": int(rng.lognormvariate(0, 0.35) * w.latency_ms),
                    "status": rng.choice(["error", "timeout"]) if failed else "success",
                    "source": "sdk",
                    "provider_reported_cost_usd": None,
                    "attributes": {},
                    "ingested_at": ts,
                }
                c = compute_cost(SimpleNamespace(**ev), book)
                events.append(ev)
                costs.append({
                    "event_id": next_id, "day": day, "price_entry_id": c.price_entry_id,
                    "input_cost_usd": c.input_cost_usd, "cached_input_cost_usd": c.cached_input_cost_usd,
                    "cache_write_cost_usd": c.cache_write_cost_usd, "output_cost_usd": c.output_cost_usd,
                    "total_cost_usd": c.total_cost_usd, "method": c.method, "computed_at": now,
                })
                key_id = None
                if w.provider == "anthropic":
                    key_id = "apikey_demo_claude_code" if w.project == "claude-code" else "apikey_demo_production"
                lines = billed.setdefault((w.provider, day), {})
                for token_type, cost in (("input", c.input_cost_usd), ("cached_input", c.cached_input_cost_usd),
                                         ("cache_write", c.cache_write_cost_usd), ("output", c.output_cost_usd)):
                    if cost:
                        line = (w.model, token_type, key_id)
                        lines[line] = lines.get(line, 0.0) + cost
                next_id += 1

    scores = _build_traces(events, seed, now)
    for i in range(0, len(events), 5_000):
        session.execute(insert(UsageEvent), events[i : i + 5_000])
        session.execute(insert(EventCost), costs[i : i + 5_000])
    if session.get_bind().dialect.name == "postgresql" and events:
        # Explicit ids bypass the serial sequence; move it past them so live ingestion doesn't collide.
        session.execute(text("SELECT setval(pg_get_serial_sequence('usage_events', 'id'), :v)"), {"v": next_id - 1})

    # Provider billing data lags ~1 day.
    session.execute(insert(BilledCost), _demo_bills({k: v for k, v in billed.items() if k[1] < end}, rng, now))
    for i in range(0, len(scores), 5_000):
        session.execute(insert(TraceScore), scores[i : i + 5_000])
    if reset:
        session.add_all(
            Budget(name=n, scope_dimension=dim, scope_value=val, monthly_limit_usd=lim, alert_threshold=t)
            for n, dim, val, lim, t in DEMO_BUDGETS
        )
    if show_caching:
        session.add(_caching_action(events, book, end))
    session.commit()
    return {"events": len(events), "estimated_cost_usd": round(sum(c["total_cost_usd"] for c in costs), 2)}
