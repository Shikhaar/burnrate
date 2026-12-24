"""Cost per successful task, savings tips checked against scored runs, and runaway-run alerts."""

from datetime import UTC, datetime, timedelta

import pytest

from burnrate.config import get_settings
from burnrate.models import Alert, TraceScore
from burnrate.schemas import EventIn, ScoreIn
from burnrate.services import alerts, insights, outcomes, runaways
from burnrate.services.ingest import ingest_events
from burnrate.services.traces import ingest_scores, list_traces


def _call(trace_id, *, cost=0.1, feature="agent", at=None, **kw):
    """A call that costs exactly `cost`: a model Burnrate has no price for, with the cost reported."""
    return EventIn(**{"provider": "acme", "model": "m1", "project": "bot", "feature": feature, "trace_id": trace_id,
                      "timestamp": at or datetime.now(UTC), "provider_reported_cost_usd": cost, **kw})


# ---- cost per successful task ----------------------------------------------------------------------------
def test_success_rules_are_parsed():
    assert outcomes.success_rules("") == {}
    assert outcomes.success_rules("resolved, answer_relevance>=0.7") == {"resolved": 0.5, "answer_relevance": 0.7}
    with pytest.raises(ValueError, match="BURNRATE_SUCCESS_SCORES"):
        outcomes.success_rules("relevance>=high")


def test_failed_runs_are_paid_for_by_the_successful_ones(session, monkeypatch):
    ingest_events(session, [_call("a", cost=1.0), _call("a", cost=1.0), _call("b", cost=3.0), _call("c", cost=1.0),
                            _call("unscored", cost=50.0), _call("other", cost=2.0, feature="solo", project="p2")])
    ingest_scores(session, [
        ScoreIn(trace_id="a", name="resolved", value=True), ScoreIn(trace_id="a", name="relevance", value=0.9),
        ScoreIn(trace_id="b", name="resolved", value=False), ScoreIn(trace_id="c", name="resolved", value=True),
        ScoreIn(trace_id="c", name="safe", value=False), ScoreIn(trace_id="other", name="relevance", value=0.4)])

    def workflow(name):
        return {w["name"]: w for w in list_traces(session, days=2)["workflows"]}[name]

    # a succeeded; b said no; c was resolved but unsafe. All three were paid for: $6 for one success.
    w = workflow("agent")
    assert (w["judged_traces"], w["success_rate"]) == (3, pytest.approx(1 / 3, abs=1e-4))
    assert w["cost_per_success_usd"] == pytest.approx(6.0)
    # A number alone is no verdict until someone says how high is good enough.
    assert (workflow("solo")["judged_traces"], workflow("solo")["cost_per_success_usd"]) == (0, None)
    assert list_traces(session, days=2)["summary"]["cost_per_success_usd"] == pytest.approx(6.0)

    monkeypatch.setattr(get_settings(), "success_scores", "resolved, relevance>=0.5")
    assert workflow("agent")["cost_per_success_usd"] == pytest.approx(3.0)  # `safe` no longer counts
    assert workflow("solo")["success_rate"] == 0 and workflow("solo")["cost_per_success_usd"] is None


def test_rate_difference_matches_published_example():
    # Newcombe (1998), method 10: 56/70 against 48/80 gives 0.0524 to 0.3339.
    low, high = outcomes.rate_difference((48, 80), (56, 70))
    assert (low, high) == (pytest.approx(0.0524, abs=1e-4), pytest.approx(0.3339, abs=1e-4))


# ---- savings tips and scored runs ------------------------------------------------------------------------
def _scored_runs(session, model, n, succeeded, **kw):
    ingest_events(session, [EventIn(provider="anthropic", model=model, project="p", feature="tag", input_tokens=1900,
                                    output_tokens=390, trace_id=f"{model}-{i}", **kw) for i in range(n)])
    session.add_all(TraceScore(trace_id=f"{model}-{i}", name="ok", data_type="BOOLEAN", value=float(i < succeeded))
                    for i in range(n))
    session.commit()


def _tip(session):
    return next((i for i in insights.generate(session) if i["kind"] == "model_downgrade"), None)


@pytest.mark.parametrize("small_ok,status", [(195, "supported"), (184, "inconclusive"), (120, None)])
def test_routing_tips_are_checked_against_scored_runs(session, small_ok, status):
    _scored_runs(session, "claude-opus-5-6", 1000, 950)
    assert _tip(session)["evidence"] == {"status": "untested", "large_runs": 1000, "small_runs": 0, "needed_runs": 30,
                                         "large_success_rate": 0.95, "small_success_rate": None}
    _scored_runs(session, "claude-haiku-5-5", 200, small_ok)
    tip = _tip(session)
    if status is None:
        assert tip is None  # the user's own scores say the small model does worse: don't recommend it
    else:
        assert (tip["evidence"]["status"], tip["evidence"]["small_runs"]) == (status, 200)


def test_a_few_scored_runs_prove_nothing(session):
    _scored_runs(session, "claude-opus-5-6", 1000, 950)
    _scored_runs(session, "claude-haiku-5-5", 29, 29)
    assert _tip(session)["evidence"]["status"] == "untested"


# ---- runaway runs ----------------------------------------------------------------------------------------
def _history(session, runs=30, cost=0.1, **kw):
    now = datetime.now(UTC)
    ingest_events(session, [_call(f"old{i}", cost=cost, at=now - timedelta(days=1 + i % 10, minutes=j), **kw)
                            for i in range(runs) for j in range(4)])


def test_a_run_far_past_its_workflows_normal_is_flagged_once(session):
    _history(session)  # normal: 4 calls, $0.40
    now = datetime.now(UTC)
    ingest_events(session, [_call("loop", at=now - timedelta(minutes=m)) for m in range(45)])  # 45 calls, $4.50
    ingest_events(session, [_call("fine", cost=1.1, at=now)])  # dearer than usual, but under 3x
    (r,) = runaways.detect(session)
    assert (r["trace_id"], r["calls"], r["severity"]) == ("loop", 45, "high")
    assert r["cost_usd"] == pytest.approx(4.5)  # the whole run, not just its last half hour
    assert "$0.40 and 4 calls" in r["message"] and "agent on m1, 45 times" in r["message"]

    assert [(a.kind, a.title) for a in alerts.evaluate(session)] == [("runaway", "Runaway run: agent")]
    ingest_events(session, [_call("loop")])
    assert alerts.evaluate(session) == [] and session.query(Alert).count() == 1


def test_a_run_stuck_on_its_first_step_is_compared_with_the_project(session):
    now = datetime.now(UTC)
    ingest_events(session, [_call(f"old{i}", feature=step, at=now - timedelta(days=1 + i % 10))
                            for i in range(30) for step in ("triage", "answer")])  # healthy runs do both steps
    ingest_events(session, [_call("stuck", feature="triage", at=now - timedelta(seconds=s)) for s in range(40)])
    (r,) = runaways.detect(session)
    assert r["trace_id"] == "stuck" and "95% of bot's runs" in r["message"]


def test_projects_sharing_a_step_name_have_their_own_normal(session):
    _history(session, cost=5.0, project="heavy")
    _history(session, project="bot2")
    ingest_events(session, [_call("loop", project="bot2") for _ in range(45)])
    ingest_events(session, [_call("usual", project="heavy", cost=5.0) for _ in range(4)])
    assert [r["trace_id"] for r in runaways.detect(session)] == ["loop"]


def test_finished_and_cheap_runs_are_left_alone(session):
    _history(session)
    now = datetime.now(UTC)
    ingest_events(session, [_call("over", at=now - timedelta(minutes=40 + m)) for m in range(45)])  # already ended
    ingest_events(session, [_call("cheap", cost=0.001, at=now - timedelta(seconds=s)) for s in range(200)])
    assert runaways.detect(session) == []


def test_a_new_workflow_has_only_the_absolute_limit(session, monkeypatch):
    ingest_events(session, [_call("new", cost=10.0) for _ in range(4)])
    assert runaways.detect(session) == []  # $40 and nothing to compare it with
    ingest_events(session, [_call("new", cost=10.0)])
    (r,) = runaways.detect(session)
    assert r["severity"] == "high" and "Still going at $50.00" in r["message"]
    monkeypatch.setattr(get_settings(), "runaway_run_usd", 0)
    assert runaways.detect(session) == []


def test_coding_sessions_are_not_runs(session):
    ingest_events(session, [_call("session", cost=100.0, operation="coding_agent")])
    assert runaways.detect(session) == []
