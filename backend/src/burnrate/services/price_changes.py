"""Announced price changes, in money: what your own usage will cost once they start.

The price list holds dated prices, including ones that haven't started yet. Everything here re-prices
usage that already happened, so the only guess is that the next month looks like the last one.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import BigInteger, cast, func
from sqlalchemy.orm import Session

from burnrate.models import EventCost, UsageEvent
from burnrate.pricing import Price, PriceBook
from burnrate.services.analytics import COST, Window, _apply_filters, _as_date, _base, _in, today

USAGE_DAYS = 30  # "a month" is the last 30 complete days
HORIZON_DAYS = 90
MIN_CHANGE_USD = 0.01
TOP_WORKLOADS = 5

TOKEN_SUMS = tuple(
    func.sum(cast(col, BigInteger))
    for col in (UsageEvent.input_tokens, UsageEvent.cached_input_tokens, UsageEvent.cache_write_tokens,
                UsageEvent.output_tokens, UsageEvent.cache_write_1h_tokens)
)  # in the order Price.cost() takes them


def _rates(p: Price) -> dict:
    return {"input_per_mtok": p.input_per_mtok, "cached_input_per_mtok": p.cached_input_per_mtok,
            "cache_write_per_mtok": p.cache_write_per_mtok, "output_per_mtok": p.output_per_mtok}


def upcoming(session: Session, on: date | None = None, horizon_days: int = HORIZON_DAYS) -> dict:
    """Price changes ahead for models in use, each with what the last 30 days would have cost before and after."""
    on = on or today()
    until = on + timedelta(days=horizon_days)
    w = Window.last(USAGE_DAYS, on - timedelta(days=1))
    book = PriceBook.from_session(session)
    rows = session.execute(
        _in(_base(UsageEvent.provider, UsageEvent.model, UsageEvent.project, UsageEvent.feature, COST, *TOKEN_SUMS), w)
        .where(EventCost.method == "priced")
        .group_by(UsageEvent.provider, UsageEvent.model, UsageEvent.project, UsageEvent.feature)
    ).all()

    changes: dict[tuple[str, str, date], dict] = {}
    for provider, model, project, feature, _, *tokens in rows:
        counts = [int(t or 0) for t in tokens]
        before = book.resolve(provider, model, on)
        for after in book.versions(provider, model):
            if not on < after.effective_from <= until or before is None:
                continue
            old, new = before.cost(*counts), after.cost(*counts)
            c = changes.setdefault((provider, after.model, after.effective_from),
                                   {"old": 0.0, "new": 0.0, "from": before, "to": after, "workloads": {}})
            c["old"] += old
            c["new"] += new
            scope = f"{project}/{feature or '*'}"
            c["workloads"][scope] = c["workloads"].get(scope, 0.0) + new - old
            before = after  # a later change is measured from this one, so changes add up

    items = []
    for (provider, model, starts), c in changes.items():
        delta = c["new"] - c["old"]
        if abs(delta) < MIN_CHANGE_USD:
            continue
        top = sorted(c["workloads"].items(), key=lambda kv: -abs(kv[1]))[:TOP_WORKLOADS]
        items.append({
            "provider": provider, "model": model, "effective_from": starts.isoformat(),
            "days_until": (starts - on).days,
            "current_monthly_usd": round(c["old"], 2), "new_monthly_usd": round(c["new"], 2),
            "delta_monthly_usd": round(delta, 2),
            "change_pct": round(delta / c["old"] * 100, 1) if c["old"] else None,
            "current_price": _rates(c["from"]), "new_price": _rates(c["to"]),
            "workloads": [{"scope": s, "delta_monthly_usd": round(d, 2)} for s, d in top if round(d, 2)],
        })
    items.sort(key=lambda i: (i["effective_from"], -abs(i["delta_monthly_usd"])))
    return {"usage_period": {"start": w.start.isoformat(), "end": w.end.isoformat()}, "horizon_days": horizon_days,
            "total_delta_monthly_usd": round(sum(i["delta_monthly_usd"] for i in items), 2), "items": items}


class Repricer:
    """Lets the forecast compare days that had different prices.

    `adjustment(day)` is what a past day would have cost extra at the prices of `on`, so a price change
    isn't mistaken for a change in usage. `factor(day)` is how much more the same usage costs on a future day.
    """

    def __init__(self, session: Session, history: Window, on: date, until: date, filters: dict | None = None):
        self._on = on
        self._adjust: dict[date, float] = {}
        self._mix: list[tuple[str, str, list[int]]] = []
        self._total = 0.0
        self._book = PriceBook.from_session(session)
        if not self._book.changes_between(history.start, until):
            return
        stmt = _in(_base(UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method, COST, *TOKEN_SUMS),
                   history).group_by(UsageEvent.day, UsageEvent.provider, UsageEvent.model, EventCost.method)
        mix: dict[tuple[str, str], list[int]] = {}
        for d, provider, model, method, cost, *tokens in session.execute(_apply_filters(stmt, filters or {})):
            day, cost, counts = _as_date(d), float(cost), [int(t or 0) for t in tokens]
            now = self._book.resolve(provider, model, on) if method == "priced" else None
            if now is None:
                self._total += cost
                continue
            if now != self._book.resolve(provider, model, day):
                self._adjust[day] = self._adjust.get(day, 0.0) + now.cost(*counts) - cost
                cost = now.cost(*counts)
            self._total += cost
            total = mix.setdefault((provider, model), [0] * len(counts))
            for i, n in enumerate(counts):
                total[i] += n
        self._mix = [(p, m, counts) for (p, m), counts in mix.items()]

    def adjustment(self, day: date) -> float:
        return self._adjust.get(day, 0.0)

    def factor(self, day: date) -> float:
        if self._total <= 0 or not self._mix or not self._book.changes_between(self._on, day):
            return 1.0
        extra = 0.0
        for provider, model, counts in self._mix:
            now, then = (self._book.resolve(provider, model, d) for d in (self._on, day))
            if now != then:
                extra += then.cost(*counts) - now.cost(*counts)
        return max(0.0, 1 + extra / self._total)
