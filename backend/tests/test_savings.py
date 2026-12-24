"""Did the tip work? Checked against changes whose true effect is known."""

import random
from datetime import date, timedelta

import pytest
from test_price_changes import M, price, use
from test_roles import _sign_in_as

from burnrate.config import get_settings
from burnrate.models import AuditLog, SavingsAction, TraceScore
from burnrate.services import insights, savings
from burnrate.services.analytics import today

CSRF = {"X-Requested-With": "burnrate"}


def ago(n):
    return today() - timedelta(days=n)


@pytest.fixture
def models(session):
    price(session, "big", (date(2025, 1, 1), 10.0))
    price(session, "small", (date(2025, 1, 1), 1.0))
    return session


def history(session, applied, before, after, calls=10, days=30, seed=1, **kw):
    """`before`/`after`: (model, input tokens per call). Traffic and prompt sizes wobble, as they do in real life."""
    rng = random.Random(seed)
    for n in range(applied + days, 0, -1):
        model, tokens = before if n > applied else after
        volume = calls * (3 if n < applied else 1)  # traffic also triples, which must not hide or fake a saving
        for _ in range(volume):
            use(session, ago(n), model, input_tokens=int(tokens * rng.uniform(0.9, 1.1)), **kw)


def action(session, applied, **kw):
    a = SavingsAction(**{"insight_id": "tip", "kind": "model_downgrade", "title": "Move chat to small",
                         "project": "app", "feature": "chat", "estimated_monthly_savings_usd": 100.0,
                         "applied_on": ago(applied), **kw})
    session.add(a)
    session.commit()
    return a


def test_real_saving_is_confirmed_even_though_traffic_tripled(models):
    history(models, 11, ("big", 100_000), ("small", 100_000))
    r = savings.measure(models, action(models, 11))
    assert r["status"] == "confirmed" and not r["final"] and r["days_measured"] == 10
    assert r["cost_per_call_before_usd"] == pytest.approx(1.0, rel=0.02)
    assert r["cost_per_call_after_usd"] == pytest.approx(0.1, rel=0.02)
    # 30 calls a day at $0.90 less each: $810 a month.
    assert r["monthly_savings_usd"] == pytest.approx(810, rel=0.02)
    assert r["low_usd"] < r["monthly_savings_usd"] < r["high_usd"]
    assert savings.report(models, None)["confirmed_monthly_savings_usd"] == r["monthly_savings_usd"]


def test_no_change_is_not_called_a_saving(models):
    """The false alarm rate: with nothing changed, a 95% range should almost never exclude zero."""
    wrong = 0
    for seed in range(12):
        history(models, 11, ("big", 100_000), ("big", 100_000), calls=5, days=14, seed=seed, feature=f"f{seed}")
        r = savings.measure(models, action(models, 11, feature=f"f{seed}"))
        wrong += r["status"] != "unclear"
    assert wrong <= 2


def test_cost_that_went_up_says_so(models):
    history(models, 11, ("small", 100_000), ("big", 100_000))
    r = savings.measure(models, action(models, 11))
    assert r["status"] == "cost_went_up" and r["monthly_savings_usd"] < 0
    assert savings.report(models, None)["confirmed_monthly_savings_usd"] == 0


def test_a_price_cut_is_not_credited_to_the_tip(session):
    """The provider halved its price on the same day; usage per call didn't change, so nothing was saved."""
    price(session, "big", (date(2025, 1, 1), 10.0), (ago(11), 5.0))
    history(session, 11, ("big", 100_000), ("big", 100_000))
    r = savings.measure(session, action(session, 11))
    assert r["status"] == "unclear"
    assert abs(r["monthly_savings_usd"]) < 15  # of roughly $450 a month


def test_fewer_failed_calls_count_as_a_saving(models):
    for n in range(40, 0, -1):
        for _ in range(10):
            use(models, ago(n), "big", input_tokens=100_000)
        if n > 10:
            for _ in range(5):
                use(models, ago(n), "big", input_tokens=100_000, status="error")
    r = savings.measure(models, action(models, 10, kind="failed_requests"))
    assert r["status"] == "confirmed"
    assert (r["cost_per_call_before_usd"], r["cost_per_call_after_usd"]) == (pytest.approx(1.5), pytest.approx(1.0))
    assert r["monthly_savings_usd"] == pytest.approx(150)


@pytest.mark.parametrize("applied, days, status", [(0, 30, "measuring"), (1, 30, "measuring"), (5, 30, "measuring"),
                                                   (11, 3, "no_baseline")])
def test_too_early_or_no_history(models, applied, days, status):
    history(models, applied, ("big", 1000), ("small", 1000), days=days)
    r = savings.measure(models, action(models, applied))
    assert r["status"] == status and r["monthly_savings_usd"] is None


def test_retired_workload_is_not_a_saving(models):
    for n in range(40, 11, -1):
        for _ in range(5):
            use(models, ago(n), "big", input_tokens=1000)
    assert savings.measure(models, action(models, 11))["status"] == "no_traffic"


def test_measurement_stops_after_30_days(models):
    history(models, 45, ("big", 100_000), ("small", 100_000), calls=3)
    a = action(models, 45)
    r = savings.measure(models, a)
    assert r["final"] and r["days_measured"] == 30 and r["status"] == "confirmed"
    use(models, ago(2), "big", input_tokens=500 * M)  # something unrelated, weeks later
    assert savings.measure(models, a)["monthly_savings_usd"] == r["monthly_savings_usd"]


@pytest.mark.parametrize("good_after, quality, counted", [(0.9, "held", True), (0.4, "dropped", False)])
def test_cheaper_but_worse_is_not_counted(models, good_after, quality, counted):
    i = 0
    for n in range(41, 0, -1):
        for k in range(40):
            i += 1
            use(models, ago(n), "big" if n > 11 else "small", input_tokens=100_000, trace_id=f"t{i}")
            good = (k / 40) < (0.9 if n > 11 else good_after)
            models.add(TraceScore(trace_id=f"t{i}", name="resolved", data_type="BOOLEAN", value=float(good)))
    models.commit()
    r = savings.measure(models, action(models, 11))
    assert r["status"] == "confirmed" and r["quality"]["status"] == quality
    assert r["quality"]["success_rate_after"] == pytest.approx(good_after)
    assert (savings.report(models, None)["confirmed_monthly_savings_usd"] > 0) is counted


def test_two_changes_to_one_workload_are_not_added_up(models):
    history(models, 15, ("big", 100_000), ("small", 100_000), calls=5)
    action(models, 15)
    action(models, 11, insight_id="tip-2", title="Cache the prompt")
    r = savings.report(models, None)
    assert {tuple(i["overlaps"]) for i in r["items"]} == {("Cache the prompt",), ("Move chat to small",)}
    assert r["confirmed_monthly_savings_usd"] == 0


def _tip(session, team=None):
    price(session, "claude-haiku-9", (date(2025, 1, 1), 1.0), provider="anthropic")
    for n in range(1, 11):
        for _ in range(5):
            use(session, ago(n), "claude-opus-4-1", provider="anthropic", input_tokens=1500, output_tokens=300,
                cache_write_tokens=0, status="success", team=team)
        use(session, ago(n), "claude-opus-4-1", provider="anthropic", input_tokens=M, status="error", team=team)
    return insights.generate(session)


def test_mark_done_and_undo(client, session):
    tip = _tip(session)[0]
    assert (tip["project"], tip["feature"]) == ("app", "chat")
    listed = {i["id"] for i in client.get("/api/insights").json()["items"]}
    assert tip["id"] in listed

    r = client.post("/api/savings", json={"insight_id": tip["id"]})
    assert r.status_code == 201 and r.json()["status"] == "measuring"
    assert r.json()["applied_on"] == today().isoformat()
    assert {i["id"] for i in client.get("/api/insights").json()["items"]} == listed - {tip["id"]}
    assert client.post("/api/savings", json={"insight_id": tip["id"]}).status_code == 409
    assert client.post("/api/savings", json={"insight_id": "made-up"}).status_code == 404
    for bad in (ago(31), today() + timedelta(days=1)):
        assert client.post("/api/savings", json={"insight_id": tip["id"], "applied_on": bad.isoformat()}
                           ).status_code == 422

    (item,) = client.get("/api/savings").json()["items"]
    assert client.delete(f"/api/savings/{item['id']}").status_code == 204
    assert client.get("/api/savings").json()["items"] == []
    assert tip["id"] in {i["id"] for i in client.get("/api/insights").json()["items"]}
    assert [a.action for a in session.query(AuditLog).order_by(AuditLog.id)] == ["savings.done", "savings.undo"]


def test_teams_only_see_their_own(client, session, monkeypatch):
    monkeypatch.setattr(get_settings(), "cookie_secure", False)
    _tip(session, team="search")
    action(session, 11, title="Everyone's")
    _sign_in_as(client, session, "sam@acme.io", teams=["search"])
    assert client.get("/api/savings").json()["items"] == []
    tip = client.get("/api/insights").json()["items"][0]
    assert client.post("/api/savings", json={"insight_id": tip["id"]}, headers=CSRF).status_code == 201
    assert [i["title"] for i in client.get("/api/savings").json()["items"]] == [tip["title"]]

    everyones = session.query(SavingsAction).filter_by(title="Everyone's").one()
    assert client.delete(f"/api/savings/{everyones.id}", headers=CSRF).status_code == 404
    _sign_in_as(client, session, "gia@acme.io", teams=["growth"])
    assert client.get("/api/savings").json()["items"] == []
    _sign_in_as(client, session, "vic@acme.io", role="viewer")
    assert len(client.get("/api/savings").json()["items"]) == 2
    assert client.post("/api/savings", json={"insight_id": tip["id"]}, headers=CSRF).status_code == 403
