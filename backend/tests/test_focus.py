"""FOCUS 1.5 export: token classes as separate charges, honest cost columns, nothing personal by default."""

import csv
import io
import json
from datetime import UTC, datetime

import pytest

from burnrate.cli import main
from burnrate.schemas import EventIn
from burnrate.services import focus
from burnrate.services.analytics import Window
from burnrate.services.ingest import ingest_events


@pytest.fixture
def usage(session):
    call = {"provider": "anthropic", "model": "claude-sonnet-4-5", "project": "support", "feature": "triage",
            "team": "cx", "customer_id": "acme", "user_id": "dev@acme.io"}
    ingest_events(session, [
        EventIn(**call, input_tokens=1000, cached_input_tokens=5000, cache_write_tokens=400, output_tokens=200),
        EventIn(**call, input_tokens=1000, output_tokens=100),
        EventIn(**{**call, "customer_id": "globex"}, input_tokens=500),
        EventIn(provider="cursor", model="auto", provider_reported_cost_usd=0.25, input_tokens=900),
        EventIn(provider="openai", model="not-a-model", input_tokens=900),
    ])
    return session


def _rows(session, **kw):
    return list(csv.DictReader(io.StringIO(focus.to_csv(session, Window.last(2), **kw))))


def test_each_token_class_is_its_own_charge(usage):
    rows = {r["SkuMeter"]: r for r in _rows(usage) if r["ServiceProviderName"] == "Anthropic"}
    assert {m: r["ConsumedQuantity"] for m, r in rows.items()} == {
        "Input Tokens": "2500", "Cached Input Tokens": "5000", "Cache Write Tokens": "400", "Output Tokens": "300"}
    details = {m: json.loads(r["SkuPriceDetails"]) for m, r in rows.items()}
    assert details["Cached Input Tokens"]["TokenCacheAction"] == "Read"
    assert details["Cache Write Tokens"]["TokenCacheAction"] == "Write"
    assert details["Input Tokens"]["TokenCacheAction"] == "Uncached"
    assert details["Output Tokens"]["TokenDirection"] == "Output"
    assert "TokenCacheAction" not in details["Output Tokens"]  # FOCUS allows it on request tokens only
    assert sum(int(r["x_RequestCount"]) for r in rows.values()) == 3  # calls aren't repeated per token class


def test_hour_long_cache_writes_are_a_charge_of_their_own(session):
    ingest_events(session, [EventIn(provider="anthropic", model="claude-opus-5-6", cache_write_tokens=1000,
                                    cache_write_1h_tokens=900)])
    rows = {r["SkuMeter"]: r for r in _rows(session)}
    assert {m: (r["ConsumedQuantity"], r["ListUnitPrice"]) for m, r in rows.items()} == {
        "Cache Write Tokens (1 Hour)": ("900", "8"), "Cache Write Tokens": ("100", "5")}
    assert len({r["SkuId"] for r in rows.values()}) == 2
    assert sum(float(r["ListCost"]) for r in rows.values()) == pytest.approx((900 * 8 + 100 * 5) / 1e6)


def test_costs_are_list_cost_and_never_claimed_as_billed(usage):
    rows = _rows(usage)
    for r in rows:
        assert (r["BilledCost"], r["EffectiveCost"]) == ("0", "0")
        if r["ListUnitPrice"]:
            assert float(r["ListCost"]) == pytest.approx(float(r["ListUnitPrice"]) * float(r["PricingQuantity"]))
    total = usage.connection().exec_driver_sql("select sum(total_cost_usd) from event_costs").scalar()
    assert sum(float(r["ListCost"]) for r in rows) == pytest.approx(total)
    filled = _rows(usage, estimate_as_billed=True)
    assert sum(float(r["BilledCost"]) for r in filled) == pytest.approx(total)


def test_calls_without_a_unit_price_have_no_sku_columns(usage):
    rows = {r["x_CostMethod"]: r for r in _rows(usage)}
    for method, cost in (("provider_reported", 0.25), ("unpriced", 0)):
        r = rows[method]
        assert float(r["ListCost"]) == cost
        assert not any(r[c] for c in ("SkuId", "SkuPriceId", "SkuMeter", "SkuPriceDetails", "ListUnitPrice",
                                      "ConsumedQuantity", "ConsumedUnit", "PricingQuantity", "PricingUnit"))


def test_periods_and_required_columns(usage):
    today = datetime.now(UTC).date()
    for r in _rows(usage):
        assert r["ChargePeriodStart"] == f"{today.isoformat()}T00:00:00Z" < r["ChargePeriodEnd"]
        assert r["BillingPeriodStart"] == f"{today.replace(day=1).isoformat()}T00:00:00Z"
        for column in ("BillingAccountId", "BillingCurrency", "ServiceName", "InvoiceIssuerName", "ServiceCategory"):
            assert r[column]
    assert focus._month(datetime(2026, 12, 24).date())[1].isoformat() == "2027-01-01"


def test_customers_and_users_are_left_out_unless_asked_for(client, usage):
    r = client.get("/api/export/focus?days=2")
    assert r.status_code == 200 and "burnrate-focus-" in r.headers["content-disposition"]
    assert "acme" not in r.text and json.loads(next(csv.DictReader(io.StringIO(r.text)))["Tags"])["team"] == "cx"
    assert "acme" in client.get("/api/export/focus?days=2&include=customer").text
    assert "dev@acme.io" in client.get("/api/export/focus?days=2&include=customer&include=user").text
    assert client.get("/api/export/focus?include=secrets").status_code == 422


def test_export_command_writes_a_file(client, usage, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("burnrate.cli.SessionLocal", lambda: usage)
    monkeypatch.setattr("burnrate.cli.init_db", lambda: None)
    out = tmp_path / "focus.csv"
    assert main(["export-focus", "--days", "2", "--out", str(out)]) == 0
    assert "FOCUS 1.5 rows" in capsys.readouterr().out
    assert out.read_text().splitlines()[0].startswith("BilledCost,BillingAccountId")
