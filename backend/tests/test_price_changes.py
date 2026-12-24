"""Announced price changes: what they add to the bill, the alert before they start, and the forecast."""

from datetime import date, datetime, time, timedelta
from uuid import uuid4

import pytest

from burnrate.models import PriceEntry, UsageEvent
from burnrate.pricing import PriceBook, compute_cost, to_event_cost
from burnrate.services import alerts, forecast, price_changes
from burnrate.services.analytics import today

M = 1_000_000


def price(session, model, *versions, provider="acme"):
    for starts, rate, *cache in versions:
        cached, write = cache or (None, None)
        session.add(PriceEntry(provider=provider, model=model, input_per_mtok=rate, output_per_mtok=rate * 5,
                               cached_input_per_mtok=cached, cache_write_per_mtok=write, effective_from=starts))
    session.commit()


def use(session, day, model, provider="acme", project="app", feature="chat", **tokens):
    e = UsageEvent(request_id=uuid4().hex, timestamp=datetime.combine(day, time(9)), day=day, provider=provider,
                   model=model, project=project, feature=feature, status=tokens.pop("status", "success"),
                   **{"input_tokens": 0, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
                      **tokens})
    session.add(e)
    session.flush()
    session.add(to_event_cost(e, compute_cost(e, PriceBook.from_session(session))))
    session.commit()
    return e


def test_change_is_priced_on_last_30_complete_days(session):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=8), 2.0))
    use(session, on - timedelta(days=1), "m-1", input_tokens=10 * M)
    use(session, on - timedelta(days=30), "m-1-2026-01-15", input_tokens=5 * M, output_tokens=M, feature="batch")
    use(session, on, "m-1", input_tokens=99 * M)                        # today isn't over
    use(session, on - timedelta(days=31), "m-1", input_tokens=99 * M)  # too old

    out = price_changes.upcoming(session)
    (item,) = out["items"]
    assert (item["model"], item["days_until"]) == ("m-1", 8)  # the dated snapshot counts under its base model
    assert (item["current_monthly_usd"], item["new_monthly_usd"]) == (20.0, 40.0)
    assert (item["delta_monthly_usd"], item["change_pct"]) == (20.0, 100.0)
    assert [w["scope"] for w in item["workloads"]] == ["app/chat", "app/batch"]
    assert out["total_delta_monthly_usd"] == 20.0


def test_later_changes_build_on_earlier_ones(session):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=5), 2.0), (on + timedelta(days=20), 3.0),
          (on + timedelta(days=200), 9.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=10 * M)
    out = price_changes.upcoming(session)
    assert [i["delta_monthly_usd"] for i in out["items"]] == [10.0, 10.0]  # the far-off one is past the horizon
    assert out["total_delta_monthly_usd"] == 20.0


def test_changes_that_cost_nothing_are_left_out(session):
    on = today()
    # Only cache writes change, and this usage writes nothing to the cache.
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=5), 1.0, None, 1.25))
    price(session, "unused", (date(2025, 1, 1), 1.0), (on + timedelta(days=5), 2.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=10 * M)
    assert price_changes.upcoming(session)["items"] == []
    use(session, on - timedelta(days=2), "m-1", cache_write_tokens=8 * M)
    assert price_changes.upcoming(session)["items"][0]["delta_monthly_usd"] == 2.0


def test_price_cut_is_shown_but_not_alerted(session):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 4.0), (on + timedelta(days=5), 1.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=10 * M)
    assert price_changes.upcoming(session)["items"][0]["delta_monthly_usd"] == -30.0
    assert [a for a in alerts._candidates(session) if a.kind == "price_rise"] == []


@pytest.mark.parametrize("extra_spend, days, severity", [(0, 8, "high"), (500, 8, "medium"), (5000, 8, None),
                                                         (0, 45, None)])
def test_alert_before_a_rise_that_matters(session, extra_spend, days, severity):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=days), 2.0))
    price(session, "steady", (date(2025, 1, 1), 1.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=20 * M)
    use(session, on - timedelta(days=2), "steady", input_tokens=extra_spend * M)
    found = [a for a in alerts._candidates(session) if a.kind == "price_rise"]
    assert [a.severity for a in found] == ([severity] if severity else [])
    if found:
        assert "m-1" in found[0].title
        assert "$40.00 a month instead of $20.00 (+$20.00)" in found[0].detail
        assert "input $1.00 to $2.00, output $5.00 to $10.00" in found[0].detail


def test_price_rise_alerts_once(session, monkeypatch):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=8), 2.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=20 * M)
    assert [a.kind for a in alerts.evaluate(session)].count("price_rise") == 1
    assert [a.kind for a in alerts.evaluate(session)].count("price_rise") == 0


def test_forecast_uses_the_price_that_will_apply(session):
    """Steady usage, price doubling on the 21st: the rest of the month must cost exactly twice as much."""
    on = date(2026, 6, 10)
    price(session, "m-1", (date(2025, 1, 1), 1.0), (date(2026, 6, 21), 2.0))
    for i in range(1, 41):
        use(session, on - timedelta(days=i), "m-1", input_tokens=10 * M)
    use(session, on, "m-1", input_tokens=10 * M)
    f = forecast.forecast_month(session, on)
    # 10 days spent, 10 more at $10, then 10 at $20.
    assert f["projected_usd"] == pytest.approx(100 + 100 + 200)
    assert f["price_changes_usd"] == pytest.approx(100)


def test_past_price_change_is_not_read_as_growth(session):
    """Same usage every day, price doubled 5 days ago: tomorrow costs the new price, not a rising trend."""
    on = date(2026, 6, 15)
    price(session, "m-1", (date(2025, 1, 1), 1.0), (date(2026, 6, 10), 2.0))
    for i in range(0, 41):
        use(session, on - timedelta(days=i), "m-1", input_tokens=10 * M)
    f = forecast.forecast_month(session, on)
    # 9 days at $10 and 6 at $20 are spent; 15 days at $20 are left.
    assert f["month_to_date_usd"] == 210
    assert f["projected_usd"] == pytest.approx(210 + 15 * 20)
    assert f["price_changes_usd"] == 0
    assert f["high_usd"] - f["low_usd"] == pytest.approx(0, abs=0.01)


def test_endpoint(client, session):
    on = today()
    price(session, "m-1", (date(2025, 1, 1), 1.0), (on + timedelta(days=8), 2.0))
    use(session, on - timedelta(days=2), "m-1", input_tokens=20 * M)
    body = client.get("/api/price-changes").json()
    assert body["items"][0]["current_price"]["input_per_mtok"] == 1.0
    assert body["items"][0]["new_price"]["input_per_mtok"] == 2.0
