"""Agent runs that are still going and already cost far more than their workflow normally does.

Spike detection works on whole days, so a stuck agent shows up the morning after. This looks at runs
(traces) with a call in the last half hour and flags one when either
- it has cost over 3x, or made over 3x the calls of, what 95% of that workflow's runs stayed under in
  the last two weeks (or of the whole project's runs, if the workflow has too few), and at least $1, or
- it has cost more than `BURNRATE_RUNAWAY_RUN_USD`, for projects too new to have a normal.

Burnrate sits outside the request path, so it warns and can't stop the run. Coding-agent sessions are
left out: they are people at work, open for hours, not unattended runs.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from burnrate.config import get_settings
from burnrate.models import EventCost, UsageEvent
from burnrate.services.analytics import Window
from burnrate.services.traces import trace_rows

ACTIVE_FOR = timedelta(minutes=30)  # two alert-timer intervals, so a run can't slip between checks
BASELINE_DAYS = 14
MIN_BASELINE_RUNS = 20
TIMES_NORMAL = 3
HIGH_TIMES_NORMAL = 10
MIN_COST_USD = 1.0
MIN_CALLS = 20
MAX_CANDIDATES = 200
MAX_PER_CHECK = 5  # if a whole workflow misbehaves, the worst few make the point


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]


def detect(session: Session, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(UTC)
    active = (
        select(UsageEvent.trace_id)
        .where(UsageEvent.timestamp >= now - ACTIVE_FOR, UsageEvent.timestamp <= now + ACTIVE_FOR,
               UsageEvent.trace_id.is_not(None), UsageEvent.operation != "coding_agent")
    )
    # What each cost as a whole, including calls from before the last half hour.
    total = func.sum(EventCost.total_cost_usd)
    costly = list(session.scalars(
        select(UsageEvent.trace_id).join(EventCost, EventCost.event_id == UsageEvent.id)
        .where(UsageEvent.trace_id.in_(active)).group_by(UsageEvent.trace_id)
        .having(total >= MIN_COST_USD).order_by(total.desc()).limit(MAX_CANDIDATES)
    ))
    if not costly:
        return []
    cap = get_settings().runaway_run_usd

    candidates: dict[str, list] = defaultdict(list)
    for row in session.execute(
        select(UsageEvent.trace_id, UsageEvent.project, UsageEvent.feature, UsageEvent.model, EventCost.total_cost_usd)
        .join(EventCost, EventCost.event_id == UsageEvent.id)
        .where(UsageEvent.trace_id.in_(costly)).order_by(UsageEvent.timestamp, UsageEvent.id)
    ):
        candidates[row.trace_id].append(row)

    running = set(session.scalars(active.distinct()))
    normal: dict[tuple[str, str | None], list[tuple[float, int]]] = defaultdict(list)
    for project in {calls[0].project for calls in candidates.values()}:
        t = trace_rows(Window.last(BASELINE_DAYS, now.date()), {"project": project})
        for trace_id, name, cost, calls in session.execute(select(t.c.trace_id, t.c.name, t.c.cost, t.c.calls)):
            if trace_id not in running:
                normal[project, name].append((float(cost), int(calls)))
                normal[project, None].append((float(cost), int(calls)))

    found = []
    for trace_id, calls in candidates.items():
        cost = sum(c.total_cost_usd for c in calls)
        features = {c.feature for c in calls if c.feature}
        name = features.pop() if len(features) == 1 else calls[0].project  # as the Traces page names it
        (step, model), repeats = Counter((c.feature, c.model) for c in calls).most_common(1)[0]
        project, whose = calls[0].project, "its"
        history = normal[project, name]
        if len(history) < MIN_BASELINE_RUNS:
            # A run stuck on its first step has only that step's name, which no healthy run goes by.
            history, whose = normal[project, None], f"{project}'s"
        times, compared = 0.0, ""
        if len(history) >= MIN_BASELINE_RUNS:
            usual_cost, usual_calls = _p95([c for c, _ in history]), _p95([n for _, n in history])
            by_cost = cost / usual_cost if usual_cost else 0.0
            by_calls = len(calls) / usual_calls if len(calls) >= MIN_CALLS else 0.0
            times = max(by_cost, by_calls)
            compared = f" 95% of {whose} runs in the last {BASELINE_DAYS} days stayed under ${usual_cost:,.2f} and " \
                       f"{usual_calls} calls."
        over_cap = bool(cap) and cost >= cap
        if times <= TIMES_NORMAL and not over_cap:
            continue
        found.append({
            "trace_id": trace_id, "name": name, "cost_usd": cost, "calls": len(calls),
            "severity": "high" if over_cap or times > HIGH_TIMES_NORMAL else "medium",
            "message": f"Still going at ${cost:,.2f} after {len(calls)} calls.{compared} Most repeated: "
                       f"{step or 'unnamed step'} on {model}, {repeats} times. Trace {trace_id}.",
        })
    found.sort(key=lambda r: r["cost_usd"], reverse=True)
    return found[:MAX_PER_CHECK]
