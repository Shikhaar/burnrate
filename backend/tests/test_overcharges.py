"""The billing check: what it claims, and just as much what it must not claim."""

import csv
import io
from datetime import date, timedelta

import pytest
from test_price_changes import M, price, use

from burnrate.models import BilledCost
from burnrate.services import overcharges
from burnrate.services.analytics import today


def bill(session, day, amount, model="small", token_type="input", provider="acme", item=None):
    session.add(BilledCost(provider=provider, day=day, model=model, token_type=token_type, amount_usd=amount,
                           line_item=item or f"{model}: {token_type}"))
    session.commit()


def ago(n):
    return today() - timedelta(days=n)


@pytest.fixture
def acme(session):
    price(session, "small", (date(2025, 1, 1), 1.0))
    price(session, "large", (date(2025, 1, 1), 3.0))
    return session


def test_steady_multiple_is_claimed_and_traced_to_the_other_model(acme):
    for n in range(1, 11):
        use(acme, ago(n), "small", input_tokens=n * M)
        bill(acme, ago(n), n * (3.0 if n <= 4 else 1.0))
    r = overcharges.find(acme, 30)
    (f,) = r["findings"]
    assert (f["kind"], f["strength"], f["ratio"], f["matches"]) == ("wrong_rate", "strong", 3.0, ["large"])
    assert (f["expected_usd"], f["billed_usd"], f["amount_usd"]) == (10.0, 30.0, 20.0)
    assert [d["date"] for d in f["days"]] == [ago(n).isoformat() for n in (4, 3, 2, 1)]
    assert (r["claim_usd"], r["ask_usd"], r["check_first_usd"]) == (20.0, 0, 0)


def test_price_that_started_too_early_is_named(session):
    price(session, "m-1", (date(2025, 1, 1), 1.0), (today() + timedelta(days=8), 2.0))
    price(session, "lookalike", (date(2025, 1, 1), 2.0))
    for n in range(1, 5):
        use(session, ago(n), "m-1", input_tokens=5 * M)
        bill(session, ago(n), 10.0, "m-1")
    (f,) = overcharges.find(session, 30)["findings"]
    assert f["matches"] == [f"m-1 from {(today() + timedelta(days=8)).isoformat()}", "lookalike"]


def test_uneven_gap_is_not_a_claim(acme):
    """An app that doesn't report its calls makes the gap move around: say so, don't blame the provider."""
    for n, extra in enumerate((1.0, 9.0, 3.0, 14.0), start=1):
        use(acme, ago(n), "small", input_tokens=10 * M)
        bill(acme, ago(n), 10.0 + extra)
    r = overcharges.find(acme, 30)
    (f,) = r["findings"]
    assert (f["kind"], f["amount_usd"], f["ratio"], f["matches"]) == ("uneven_gap", 27.0, None, [])
    assert r["claim_usd"] == 0 and r["check_first_usd"] == 27.0


def test_two_bad_days_are_too_few_to_call_a_rate(acme):
    for n in (1, 2):
        use(acme, ago(n), "small", input_tokens=10 * M)
        bill(acme, ago(n), 30.0)
    assert [f["kind"] for f in overcharges.find(acme, 30)["findings"]] == ["uneven_gap"]


def test_charge_landing_on_the_next_day_is_not_a_finding(acme):
    for n, billed in ((4, 10.0), (3, 6.0), (2, 14.0), (1, 10.0)):
        use(acme, ago(n), "small", input_tokens=10 * M)
        bill(acme, ago(n), billed)
    assert overcharges.find(acme, 30)["findings"] == []


def test_small_drift_is_normal(acme):
    for n in range(1, 11):
        use(acme, ago(n), "small", input_tokens=100 * M)
        bill(acme, ago(n), 101.5)
    assert overcharges.find(acme, 30)["findings"] == []


def test_calls_burnrate_never_saw_are_a_logging_question(acme):
    use(acme, ago(1), "small", input_tokens=10 * M)
    bill(acme, ago(1), 10.0)
    bill(acme, ago(1), 25.0, "large")
    bill(acme, ago(2), 4.0, "small")
    r = overcharges.find(acme, 30)
    assert [(f["kind"], f["model"], f["amount_usd"]) for f in r["findings"]] == [
        ("no_calls_logged", "large", 25.0), ("no_calls_logged", "small", 4.0)]
    assert r["claim_usd"] == 0


@pytest.mark.parametrize("charged, found", [(True, True), (False, False)])
def test_failed_calls_only_when_the_bill_needs_them(acme, charged, found):
    for n in range(1, 6):
        use(acme, ago(n), "small", input_tokens=10 * M)
        failed = use(acme, ago(n), "small", input_tokens=M, status="error")
        bill(acme, ago(n), 11.0 if charged else 10.0)
    findings = overcharges.find(acme, 30)["findings"]
    assert [f["kind"] for f in findings] == (["failed_calls"] if found else [])
    if found:
        assert (findings[0]["amount_usd"], findings[0]["failed_requests"], findings[0]["strength"]) == (5.0, 5, "ask")
        assert failed.request_id in {r["request_id"] for r in findings[0]["request_ids"]}


def test_model_without_a_list_price_is_never_a_finding(acme):
    for n in range(1, 5):
        use(acme, ago(n), "mystery", input_tokens=10 * M)
        bill(acme, ago(n), 50.0, "mystery")
    r = overcharges.find(acme, 30)
    assert r["findings"] == [] and r["unpriced_models"] == ["acme/mystery"]


def test_totals_and_extras_are_reported_as_not_checked(acme):
    use(acme, ago(1), "small", input_tokens=10 * M)
    bill(acme, ago(1), 10.0)
    acme.add_all([BilledCost(provider="acme", day=ago(1), line_item="Web search", amount_usd=5.0),
                  BilledCost(provider="acme", day=ago(2), line_item="total", amount_usd=99.0)])
    acme.commit()
    r = overcharges.find(acme, 30)
    assert r["findings"] == []
    (p,) = r["providers"]
    assert (p["days_checked"], p["days_without_items"], p["not_for_tokens_usd"]) == (1, 1, 104.0)
    text = overcharges.to_markdown(r)
    assert "Nothing on these bills looks too high." in text and "1 day has only a total" in text


def test_report_and_csv(client, acme):
    for n in range(1, 5):
        use(acme, ago(n), "small", input_tokens=5 * M)
        bill(acme, ago(n), 15.0)
    body = client.get("/api/reconciliation/findings").json()
    assert "3x the list price" in body["findings"][0]["explanation"]
    md = client.get("/api/reconciliation/report")
    assert "attachment" in md.headers["content-disposition"] and md.headers["content-type"].startswith("text/markdown")
    for part in ("**$40.00 worth claiming**", "at the price of large", "Rule out first:", "Draft message to acme",
                 "What this doesn't cover"):
        assert part in md.text, part
    assert "example data" not in md.text
    rows = list(csv.DictReader(io.StringIO(client.get("/api/reconciliation/report?format=csv").text)))
    assert len(rows) == 4 and {r["difference_usd"] for r in rows} == {"10.0"}
    assert client.get("/api/reconciliation/findings?provider=other").json()["providers"] == []


def test_names_from_outside_cant_break_the_report(session):
    evil = "=cmd|'/c calc'!A1<img src=x>"
    for n in range(1, 3):
        use(session, ago(n), "known", input_tokens=1)
        bill(session, ago(n), 20.0, evil)
    r = overcharges.find(session, 30)
    assert "<img" not in overcharges.to_markdown(r) and "cmd|" not in overcharges.to_markdown(r)
    assert all(row["model"].startswith("'=") for row in csv.DictReader(io.StringIO(overcharges.to_csv(r))))
