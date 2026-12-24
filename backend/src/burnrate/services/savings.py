"""Did a savings tip work? Compares a workload before and after the day someone acted on it.

Total spend can't answer that, because traffic, prices and other work change too. So this compares cost per
successful call, with both periods priced at the same price list. The day of the change is left out. The
range comes from how much cost per call varies from day to day, so a saving is only "confirmed" when it is
bigger than normal variation. If the workload's runs are scored, their success rate is compared as well: a
change that makes answers worse isn't a saving.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, timedelta

from sqlalchemy import Select, case, func, select
from sqlalchemy.orm import Session

from burnrate.models import EventCost, SavingsAction, UsageEvent
from burnrate.pricing import PriceBook
from burnrate.services import insights, outcomes
from burnrate.services.analytics import COST, Window, _as_date, _base, _in, today
from burnrate.services.price_changes import TOKEN_SUMS

COMPARE_DAYS = 30
MIN_DAYS = 7  # days with traffic needed on each side
MIN_CALLS = 50
Z = 1.96


class NotListed(LookupError):
    """The tip isn't on the current list, so there is nothing to measure against."""


class AlreadyDone(ValueError):
    """This tip is already being measured."""


def visible(session: Session, teams: Sequence[str] | None) -> list[SavingsAction]:
    """What this viewer may see: everything, or only tips worked out from their own teams' usage."""
    rows = session.scalars(select(SavingsAction).order_by(SavingsAction.applied_on.desc(), SavingsAction.id.desc()))
    return [a for a in rows if teams is None or (a.teams is not None and set(a.teams) <= set(teams))]


def _same_view(action: SavingsAction, teams: Sequence[str] | None) -> bool:
    return (set(action.teams) if action.teams is not None else None) == (set(teams) if teams is not None else None)


def open_tips(session: Session, teams: Sequence[str] | None) -> list[dict]:
    """Tips still to act on. One that was just done stays hidden until the usage it came from has aged out."""
    since = today() - timedelta(days=insights.WINDOW_DAYS)
    done = {a.insight_id for a in visible(session, teams) if a.applied_on > since and _same_view(a, teams)}
    return [i for i in insights.generate(session) if i["id"] not in done]


def mark_done(session: Session, insight_id: str, applied_on: date, teams: Sequence[str] | None,
              created_by: str | None) -> SavingsAction:
    tip = next((i for i in insights.generate(session) if i["id"] == insight_id), None)
    if tip is None:
        raise NotListed(insight_id)
    if all(i["id"] != insight_id for i in open_tips(session, teams)):
        raise AlreadyDone(insight_id)
    action = SavingsAction(
        insight_id=insight_id, kind=tip["kind"], title=tip["title"], project=tip["project"], feature=tip["feature"],
        teams=sorted(teams) if teams is not None else None,
        estimated_monthly_savings_usd=tip["estimated_monthly_savings_usd"], applied_on=applied_on,
        created_by=created_by)
    session.add(action)
    return action


def _workload(stmt: Select, a: SavingsAction, w: Window) -> Select:
    stmt = _in(stmt, w).where(
        UsageEvent.project == a.project,
        UsageEvent.feature.is_(None) if a.feature is None else UsageEvent.feature == a.feature)
    return stmt.where(UsageEvent.team.in_(a.teams)) if a.teams is not None else stmt


def _daily(session: Session, a: SavingsAction, w: Window, book: PriceBook, priced_on: date
           ) -> dict[date, tuple[float, int]]:
    """Cost at the prices of `priced_on`, and successful calls, per day with traffic."""
    good = func.sum(case((UsageEvent.status == "success", 1), else_=0))
    stmt = _workload(
        _base(UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method, COST, good, *TOKEN_SUMS), a, w
    ).group_by(UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method)
    out: dict[date, tuple[float, int]] = {}
    for d, provider, model, method, cost, n, *tokens in session.execute(stmt):
        price = book.resolve(provider, model, priced_on) if method == "priced" else None
        cost = price.cost(*(int(t or 0) for t in tokens)) if price else float(cost)
        total, calls = out.get(_as_date(d), (0.0, 0))
        out[_as_date(d)] = (total + cost, calls + int(n))
    return out


def _per_call(days: dict[date, tuple[float, int]]) -> tuple[float, float]:
    """Cost per successful call and its variance, treating each day as one observation (ratio estimator)."""
    calls = sum(n for _, n in days.values())
    rate = sum(c for c, _ in days.values()) / calls
    spread = sum((c - rate * n) ** 2 for c, n in days.values())
    return rate, spread * len(days) / (len(days) - 1) / calls**2


def _quality(session: Session, a: SavingsAction, before: Window, after: Window) -> dict:
    v = outcomes.verdicts()

    def judged(w: Window) -> tuple[int, int]:
        runs = _workload(select(UsageEvent.trace_id).distinct(), a, w)
        runs = runs.where(UsageEvent.trace_id.is_not(None)).subquery()
        n, ok = session.execute(
            select(func.count(), func.coalesce(func.sum(v.c.success), 0)).select_from(runs)
            .join(v, v.c.trace_id == runs.c.trace_id)).one()
        return int(ok), int(n)

    (ok_b, n_b), (ok_a, n_a) = judged(before), judged(after)
    status = "not_scored"
    if n_b >= insights.MIN_JUDGED_RUNS and n_a >= insights.MIN_JUDGED_RUNS:
        low, high = outcomes.rate_difference((ok_b, n_b), (ok_a, n_a))
        status = "held" if low >= -insights.ACCEPTED_DROP else "dropped" if high < 0 else "unclear"
    return {"status": status, "runs_before": n_b, "runs_after": n_a, "needed_runs": insights.MIN_JUDGED_RUNS,
            "success_rate_before": round(ok_b / n_b, 4) if n_b else None,
            "success_rate_after": round(ok_a / n_a, 4) if n_a else None}


def measure(session: Session, a: SavingsAction, others: Sequence[SavingsAction] = (), book: PriceBook | None = None,
            on: date | None = None) -> dict:
    """The comparison for one tip. `status`: measuring, confirmed, unclear, cost_went_up, no_baseline or no_traffic."""
    on = on or today()
    before = Window(a.applied_on - timedelta(days=COMPARE_DAYS), a.applied_on - timedelta(days=1))
    last = a.applied_on + timedelta(days=COMPARE_DAYS)
    yesterday = on - timedelta(days=1)  # today isn't over
    after = Window(a.applied_on + timedelta(days=1), min(yesterday, last))
    out = {
        "id": a.id, "insight_id": a.insight_id, "kind": a.kind, "title": a.title,
        "scope": f"{a.project}/{a.feature or '*'}", "applied_on": a.applied_on.isoformat(),
        "estimated_monthly_savings_usd": round(a.estimated_monthly_savings_usd, 2),
        "status": "measuring", "final": yesterday >= last,
        "days_measured": max(0, after.days), "days_needed": MIN_DAYS,
        "calls_before": 0, "calls_after": 0, "cost_per_call_before_usd": None, "cost_per_call_after_usd": None,
        "monthly_savings_usd": None, "low_usd": None, "high_usd": None, "quality": None,
        # Two changes to one workload in the same weeks can't be told apart.
        "overlaps": [o.title for o in others if o.id != a.id and (o.project, o.feature) == (a.project, a.feature)
                     and before.start <= o.applied_on <= last],
    }
    if after.days < 1:
        return out
    book = book or PriceBook.from_session(session)
    b, c = (_daily(session, a, w, book, after.end) for w in (before, after))
    calls_b, calls_c = (sum(n for _, n in days.values()) for days in (b, c))
    out |= {"calls_before": calls_b, "calls_after": calls_c}
    if len(b) < MIN_DAYS or calls_b < MIN_CALLS:
        return out | {"status": "no_baseline"}
    if after.days >= MIN_DAYS and not calls_c:
        return out | {"status": "no_traffic"}
    if len(c) < MIN_DAYS or calls_c < MIN_CALLS:
        return out

    (rate_b, var_b), (rate_c, var_c) = _per_call(b), _per_call(c)
    monthly_calls = calls_c / after.days * 30
    margin = Z * math.sqrt(var_b + var_c)
    low, high = ((rate_b - rate_c + m) * monthly_calls for m in (-margin, margin))
    return out | {
        "status": "confirmed" if low > 0 else "cost_went_up" if high < 0 else "unclear",
        "cost_per_call_before_usd": rate_b, "cost_per_call_after_usd": rate_c,
        "monthly_savings_usd": round((rate_b - rate_c) * monthly_calls, 2) + 0.0,
        "low_usd": round(low, 2) + 0.0, "high_usd": round(high, 2) + 0.0,
        "quality": _quality(session, a, before, after),
    }


def report(session: Session, teams: Sequence[str] | None) -> dict:
    actions = visible(session, teams)
    book = PriceBook.from_session(session)
    items = [measure(session, a, actions, book) for a in actions]
    # A saving that made answers worse, or shares its weeks with another change, isn't added up.
    counted = [i for i in items if i["status"] == "confirmed" and not i["overlaps"]
               and i["quality"]["status"] != "dropped"]
    return {"items": items, "confirmed_monthly_savings_usd": round(sum(i["monthly_savings_usd"] for i in counted), 2)}
