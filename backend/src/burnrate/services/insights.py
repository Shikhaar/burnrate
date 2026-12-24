"""Cost-optimization recommendations derived from the last 30 days of usage.

Each rule estimates monthly savings from observed traffic, so recommendations are ranked by money,
not by how clever the rule is.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from burnrate.models import EventCost, UsageEvent
from burnrate.pricing import MTOK, PriceBook, snapshot_of
from burnrate.services import outcomes
from burnrate.services.analytics import Window, _base, _in

WINDOW_DAYS = 30
MONTH_FACTOR = 30 / WINDOW_DAYS

# Each provider's current small model, and the larger models whose light traffic is worth testing on it.
# Targets must still be sold: suggesting a move to a retired model helps nobody.
SMALL_MODEL = {
    "openai": "gpt-6-luna",
    "anthropic": "claude-haiku-5-5",
    "google": "gemini-3.5-flash-lite",
    "mistral": "mistral-small-2603",
}
LARGE_MODELS = {
    "openai": (
        "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-6.1-terra",
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.5", "gpt-5.4", "gpt-5.2", "gpt-5.1", "gpt-5", "gpt-4.1", "gpt-4o",
        "o3",
    ),
    "anthropic": (
        "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
        "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7",
        "claude-opus-4-6", "claude-opus-4-5", "claude-opus-4-1", "claude-opus-4",
        "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6", "claude-sonnet-4-5",
        "claude-sonnet-4",
    ),
    "google": (
        "gemini-4-carbon", "gemini-4-neon", "gemini-4-argon", "gemini-helium", "gemini-4-hydrogen",
        "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.1-pro-preview", "gemini-2.5-pro",
    ),
    "mistral": ("mistral-large", "mistral-large-4"),
}
LIGHT_INPUT_TOKENS = 2_000
LIGHT_OUTPUT_TOKENS = 400
CACHE_MIN_AVG_INPUT = 4_000
CACHE_MAX_HIT_RATIO = 0.15
ASSUMED_CACHEABLE_SHARE = 0.5
MIN_SAVINGS_USD = 10.0
# Checking a routing tip against scored runs: how many each model needs, and how much worse the small
# model's success rate may be (at the pessimistic end of its 95% range) and still count as "as good".
MIN_JUDGED_RUNS = 30
ACCEPTED_DROP = 0.05


def _workloads(session: Session, w: Window):
    stmt = _in(
        _base(
            UsageEvent.provider,
            UsageEvent.model,
            UsageEvent.project,
            UsageEvent.feature,
            func.count(UsageEvent.id),
            func.sum(UsageEvent.input_tokens),
            func.sum(UsageEvent.cached_input_tokens),
            func.sum(UsageEvent.cache_write_tokens),
            func.sum(UsageEvent.output_tokens),
            func.sum(EventCost.total_cost_usd),
        ),
        w,
    ).where(UsageEvent.status == "success")
    return session.execute(
        stmt.group_by(UsageEvent.provider, UsageEvent.model, UsageEvent.project, UsageEvent.feature)
    ).all()


def _evidence(session: Session, w: Window, project: str, feature: str | None, large: str, small: str) -> dict:
    """What this workload's own scored runs say about moving it from `large` to `small`.

    Runs are compared as two groups, not task by task, so a fair test sends both models similar work.
    """
    v = outcomes.verdicts()
    runs = (
        _in(select(UsageEvent.trace_id, UsageEvent.model).distinct(), w)
        .where(UsageEvent.project == project, UsageEvent.feature == feature, UsageEvent.trace_id.is_not(None))
        .subquery()
    )
    by_trace: dict[str, tuple[set[bool], int]] = {}
    for trace_id, model, success in session.execute(
        select(runs.c.trace_id, runs.c.model, v.c.success).join(v, v.c.trace_id == runs.c.trace_id)
    ):
        side = False if model == large else True if snapshot_of(model, small) else None
        if side is not None:
            by_trace.setdefault(trace_id, (set(), int(success)))[0].add(side)
    counts = {False: [0, 0], True: [0, 0]}  # [succeeded, judged]
    for sides, success in by_trace.values():
        if len(sides) == 1:  # a run that used both models says nothing about either
            side = counts[next(iter(sides))]
            side[0] += success
            side[1] += 1
    (big_ok, big_n), (small_ok, small_n) = counts[False], counts[True]
    out = {"status": "untested", "large_runs": big_n, "small_runs": small_n, "needed_runs": MIN_JUDGED_RUNS,
           "large_success_rate": round(big_ok / big_n, 4) if big_n else None,
           "small_success_rate": round(small_ok / small_n, 4) if small_n else None}
    if big_n >= MIN_JUDGED_RUNS and small_n >= MIN_JUDGED_RUNS:
        low, high = outcomes.rate_difference((big_ok, big_n), (small_ok, small_n))
        out["status"] = "supported" if low >= -ACCEPTED_DROP else "contradicted" if high < 0 else "inconclusive"
    return out


def generate(session: Session) -> list[dict]:
    w = Window.last(WINDOW_DAYS)
    book = PriceBook.from_session(session)
    out: list[dict] = []

    for provider, model, project, feature, n, inp, cached, written, outp, cost in _workloads(session, w):
        inp, cached, written, outp, cost = int(inp), int(cached), int(written), int(outp), float(cost)
        scope = f"{project}/{feature or '*'}"
        avg_in = (inp + cached + written) / n
        avg_out = outp / n

        # 1) Premium model on light requests -> cheaper tier.
        is_large = any(snapshot_of(model, m) for m in LARGE_MODELS.get(provider, ()))
        if is_large and avg_in <= LIGHT_INPUT_TOKENS and avg_out <= LIGHT_OUTPUT_TOKENS:
            target = SMALL_MODEL[provider]
            tp = book.resolve(provider, target, w.end)
            if tp:
                cached_rate = tp.input_per_mtok if tp.cached_input_per_mtok is None else tp.cached_input_per_mtok
                write_rate = tp.input_per_mtok if tp.cache_write_per_mtok is None else tp.cache_write_per_mtok
                alt = (inp * tp.input_per_mtok + cached * cached_rate + written * write_rate
                       + outp * tp.output_per_mtok) / MTOK
                savings = (cost - alt) * MONTH_FACTOR
                evidence = (_evidence(session, w, project, feature, model, target)
                            if savings >= MIN_SAVINGS_USD else None)
                # Don't recommend what the user's own scores show does worse.
                if evidence and evidence["status"] != "contradicted":
                    out.append({
                        "id": f"downgrade:{provider}:{model}:{scope}",
                        "kind": "model_downgrade",
                        "title": f"Route {scope} from {model} to {target}",
                        "detail": f"{n:,} requests averaged {avg_in:,.0f} input / {avg_out:,.0f} output tokens. "
                                  f"Light, short-form traffic like this rarely needs a frontier model; "
                                  f"A/B test {target} on it.",
                        "estimated_monthly_savings_usd": round(savings, 2),
                        "scope": scope,
                        "evidence": evidence,
                    })

        # 2) Long, repeated prompts with little caching -> prompt caching.
        price = book.resolve(provider, model, w.end)
        hit_ratio = cached / (inp + cached) if inp + cached else 0.0
        if (price and price.cached_input_per_mtok is not None and avg_in >= CACHE_MIN_AVG_INPUT
                and hit_ratio <= CACHE_MAX_HIT_RATIO):
            cacheable = inp * ASSUMED_CACHEABLE_SHARE
            savings = cacheable * (price.input_per_mtok - price.cached_input_per_mtok) / MTOK * MONTH_FACTOR
            if savings >= MIN_SAVINGS_USD:
                out.append({
                    "id": f"cache:{provider}:{model}:{scope}",
                    "kind": "prompt_caching",
                    "title": f"Enable prompt caching for {scope}",
                    "detail": f"Prompts average {avg_in:,.0f} tokens but only {hit_ratio:.0%} are cache hits on "
                              f"{model}. Caching a stable ~{ASSUMED_CACHEABLE_SHARE:.0%} prefix (system prompt, "
                              f"tools, retrieved docs) cuts that input cost by ~90%.",
                    "estimated_monthly_savings_usd": round(savings, 2),
                    "scope": scope,
                })

    # 3) Money burned on failed calls.
    failed = session.execute(
        _in(_base(UsageEvent.project, UsageEvent.feature, func.count(UsageEvent.id),
                  func.sum(EventCost.total_cost_usd)), w)
        .where(UsageEvent.status != "success")
        .group_by(UsageEvent.project, UsageEvent.feature)
    ).all()
    for project, feature, n, cost in failed:
        savings = float(cost) * MONTH_FACTOR
        if savings >= MIN_SAVINGS_USD:
            scope = f"{project}/{feature or '*'}"
            out.append({
                "id": f"errors:{scope}",
                "kind": "failed_requests",
                "title": f"Stop paying for failed calls in {scope}",
                "detail": f"{n:,} requests ended in error/timeout but still consumed tokens. Add timeouts, "
                          f"cap retries with backoff, and validate inputs before calling the model.",
                "estimated_monthly_savings_usd": round(savings, 2),
                "scope": scope,
            })

    out.sort(key=lambda i: i["estimated_monthly_savings_usd"], reverse=True)
    return out
