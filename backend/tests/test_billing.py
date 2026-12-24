"""Itemized provider bills: the three billing connectors, replacing a day's bill, and explaining a gap."""

import base64
import json
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from burnrate.config import get_settings
from burnrate.connectors import sync_billing
from burnrate.connectors.anthropic import fetch_anthropic_costs
from burnrate.connectors.google_billing import GoogleBillingError, fetch_google_costs, parse_sku
from burnrate.models import BilledCost
from burnrate.schemas import EventIn
from burnrate.services.ingest import ingest_events
from burnrate.services.reconciliation import reconcile


def _mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _yesterday():
    return datetime.now(UTC).date() - timedelta(days=1)


# ---- Anthropic analytics ---------------------------------------------------------------------------------
def _cost(day, amount, token_type="output_tokens", cost_type="tokens", key="apikey_1", model="claude-opus-5-6"):
    return {"starting_at": f"{day}T00:00:00Z", "ending_at": f"{day + timedelta(days=1)}T00:00:00Z",
            "group": {"model": model, "api_key_id": key, "cost_type": cost_type, "token_type": token_type},
            "cost": {"currency": "USD", "amount": amount, "list_amount": amount, "requests": None}}


def test_anthropic_bills_are_itemized_by_model_token_type_and_key():
    day = date(2026, 12, 1)
    rows = [_cost(day, "1234.5"), _cost(day, "10", "uncached_input_tokens"), _cost(day, "2", "cache_read_input_tokens"),
            _cost(day, "3", "cache_creation.ephemeral_5m_input_tokens"),
            _cost(day, "4", "cache_creation.ephemeral_1h_input_tokens"), _cost(day, "50", None, "web_search"),
            _cost(day, "0", key="apikey_2")]

    def handler(req):
        p = req.url.params
        assert req.headers["anthropic-beta"] and p["time_bucket_width"] == "1d"
        assert p.get_list("group_by[]") == ["model", "api_key_id", "cost_type", "token_type"]
        page = p.get("page")
        return httpx.Response(200, json={"data": rows[3:] if page else rows[:3], "has_more": not page,
                                         "next_page": None if page else "p2",
                                         "data_refreshed_at": "2026-12-02T03:00:00Z"})

    lines = fetch_anthropic_costs(_mock(handler), "k", day, today=date(2026, 12, 2))
    assert [(x.token_type, round(x.amount_usd, 4)) for x in lines] == [
        ("output", 12.345), ("input", 0.1), ("cached_input", 0.02), ("cache_write", 0.03), ("cache_write", 0.04),
        (None, 0.5)]
    assert len({x.line_item for x in lines}) == 6  # both kinds of cache write keep their own line
    assert {(x.model, x.api_key_id) for x in lines} == {("claude-opus-5-6", "apikey_1")}


def test_anthropic_days_still_filling_up_are_left_for_later():
    d1, d2, d3 = (date(2026, 12, d) for d in (1, 2, 3))
    body = {"data": [_cost(d1, "0"), _cost(d2, "100"), _cost(d3, "5")], "has_more": False,
            "data_refreshed_at": "2026-12-03T23:00:00Z"}
    lines = fetch_anthropic_costs(_mock(lambda r: httpx.Response(200, json=body)), "k", d1, today=date(2026, 12, 4))
    assert [(x.day, x.amount_usd) for x in lines] == [(d2, 1.0), (d1, 0.0)]  # d1 really cost nothing; d3 isn't done
    empty = {"data": [], "has_more": False, "data_refreshed_at": None}
    assert fetch_anthropic_costs(_mock(lambda r: httpx.Response(200, json=empty)), "k", d1, today=d3) == []


def test_anthropic_expired_cursor_starts_the_range_again():
    day, calls = date(2026, 12, 1), []

    def handler(req):
        calls.append(req.url.params.get("page"))
        if len(calls) == 2:
            return httpx.Response(410, json={})
        more = len(calls) in (1, 3)
        return httpx.Response(200, json={"data": [_cost(day, "100", key=f"k{more}")], "has_more": more,
                                         "next_page": "p2" if more else None,
                                         "data_refreshed_at": "2026-12-02T03:00:00Z"})

    lines = fetch_anthropic_costs(_mock(handler), "k", day, today=date(2026, 12, 2))
    assert calls == [None, "p2", None, "p2"] and sum(x.amount_usd for x in lines) == pytest.approx(2.0)


def test_anthropic_asks_for_a_month_at_a_time_and_nothing_before_2026():
    ranges = []

    def handler(req):
        ranges.append((req.url.params["starting_at"][:10], req.url.params["ending_at"][:10]))
        return httpx.Response(200, json={"data": [], "has_more": False, "data_refreshed_at": None})

    fetch_anthropic_costs(_mock(handler), "k", date(2025, 12, 1), today=date(2026, 2, 10))
    assert ranges == [("2026-01-01", "2026-02-01"), ("2026-02-01", "2026-02-10")]


# ---- storing a bill --------------------------------------------------------------------------------------
def test_a_synced_day_replaces_what_was_stored_for_it(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "openai_admin_key", "sk-admin-test")
    day, before = _yesterday(), _yesterday() - timedelta(days=1)
    session.add_all([
        BilledCost(provider="openai", day=day, line_item="old name", amount_usd=9.0),
        BilledCost(provider="openai", day=before, line_item="old name", amount_usd=8.0),
        BilledCost(provider="anthropic", day=day, line_item="other provider", amount_usd=7.0)])
    session.commit()

    def bucket(d, *results):
        return {"start_time": int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()), "results": list(results)}

    def handler(req):
        def line(item, v, token_type):
            return {"amount": {"value": v}, "line_item": item, "model": "gpt-5.6-sol", "token_type": token_type}
        return httpx.Response(200, json={"has_more": False, "data": [
            bucket(day, line("gpt-5.6-sol, input_tokens", 3.0, "input"),
                   line("gpt-5.6-sol, cache writes", 1.0, "input_cache_write_30m"),
                   line("web search", 0.5, None)),
            bucket(datetime.now(UTC).date(), line("gpt-5.6-sol, input_tokens", 0.1, "input"))]})

    assert sync_billing(session, "openai", before, _mock(handler)) == 3
    stored = {(b.provider, b.day, b.line_item): (b.amount_usd, b.token_type) for b in session.query(BilledCost)}
    assert stored == {
        ("openai", day, "gpt-5.6-sol, input_tokens"): (3.0, "input"),
        ("openai", day, "gpt-5.6-sol, cache writes"): (1.0, "cache_write"),
        ("openai", day, "web search"): (0.5, None),
        ("openai", before, "old name"): (8.0, None),  # not in this answer, so not touched
        ("anthropic", day, "other provider"): (7.0, None)}  # and today's part-day bill isn't stored


# ---- Google ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("sku,expected", [  # names from Google's published SKU lists
    ("Gemini 3.5 Flash Lite Global Text Input - Batch Predictions", ("gemini-3.5-flash-lite", "input")),
    ("Gemini 3.5 Flash Global Image Input Caching Off-Peak", ("gemini-3.5-flash", "cached_input")),
    ("Gemini 2.5 Flash GA Thinking Text Output - Batch Predictions", ("gemini-2.5-flash", "output")),
    ("Gemini 2.5 Flash Image Input (Long) - Predictions", ("gemini-2.5-flash", "input")),
    ("Gemini 2.5 Pro Input Audio Caching (Long)", ("gemini-2.5-pro", "cached_input")),
    ("Gemini 1.5 Flash Image Cached Input (Long) - Predictions", ("gemini-1.5-flash", "cached_input")),
    ("Gemini 3.1 Flash Image Global Text Input - Predictions", ("gemini-3.1-flash-image", "input")),
    ("Gemini 3.1 Flash Lite Image Global Image Input - Predictions", ("gemini-3.1-flash-lite-image", "input")),
    ("Gemini 4 Argon Cyber Permissive Global Text Output - Flex Predictions", ("gemini-4-argon-cyber", "output")),
    ("Gemini 3.5 Flash Tuned Global Audio Input Flex - Predictions", ("gemini-3.5-flash-tuned", "input")),
    ("Gemini 4 Neon Regional Image Input Caching Read Online Predictions", ("gemini-4-neon", "cached_input")),
    ("Gemini Helium Global Text Output - Predictions", ("gemini-helium", "output")),
    ("Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Input - Predictions", ("gemini-3.1-pro", "input")),
    ("Gemini 3.1 Flash Lite Video Input Caching Storage", (None, None)),  # per hour, not per token
    ("CodeMender Gemini 4 Carbon Global Text Input", (None, None)),
    ("Vertex AI: Provisioned Throughput 1 week", (None, None)),
])
def test_google_sku_names(sku, expected):
    assert parse_sku(sku) == expected


@pytest.fixture
def service_account(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    path = tmp_path / "sa.json"
    path.write_text(json.dumps({"type": "service_account", "project_id": "acme-billing", "private_key": pem,
                                "client_email": "burnrate@acme-billing.iam.gserviceaccount.com"}))
    return key.public_key(), str(path)


TABLE = "acme-billing.billing.gcp_billing_export_v1_0123AB_4567CD_89EF01"


def test_google_bill_comes_from_the_bigquery_export(service_account):
    public_key, path = service_account
    row = ["2026-12-01", "Vertex AI", "Gemini 3.5 Flash Lite Global Text Input - Predictions", "1.25"]
    row2 = ["2026-12-01", "Vertex AI", "Grounding with Google Search", "0.4"]
    job = {"projectId": "acme-billing", "jobId": "j1", "location": "europe-west1"}
    polls = []

    def page(*rows, **kw):
        return httpx.Response(200, json={"jobComplete": True, "jobReference": job,
                                         "rows": [{"f": [{"v": v} for v in r]} for r in rows], **kw})

    def handler(req):
        if req.url.host == "oauth2.googleapis.com":
            head, claims, sig = parse_qs(req.content.decode())["assertion"][0].split(".")
            public_key.verify(base64.urlsafe_b64decode(sig + "=="), f"{head}.{claims}".encode(), padding.PKCS1v15(),
                              hashes.SHA256())
            assert json.loads(base64.urlsafe_b64decode(claims + "=="))["scope"].endswith("bigquery.readonly")
            return httpx.Response(200, json={"access_token": "tok"})
        assert req.headers["authorization"] == "Bearer tok"
        if req.method == "POST":
            body = json.loads(req.content)
            params = {p["name"]: p["parameterValue"] for p in body["queryParameters"]}
            assert (params["start"]["value"], params["end"]["value"]) == ("2026-11-24", "2026-12-23")
            assert params["services"]["arrayValues"] == [{"value": "Vertex AI"}] and TABLE in body["query"]
            assert body["location"] == "europe-west1" and int(body["maximumBytesBilled"]) > 0
            return httpx.Response(200, json={"jobComplete": False, "jobReference": job})
        polls.append(dict(req.url.params))
        assert req.url.path.endswith("/projects/acme-billing/queries/j1")
        return page(row2) if req.url.params.get("pageToken") else page(row, pageToken="p2")

    lines = list(fetch_google_costs(_mock(handler), TABLE, path, ["Vertex AI"], date(2026, 11, 24), "europe-west1",
                                    today=date(2026, 12, 24)))
    assert [(x.amount_usd, x.model, x.token_type) for x in lines] == [
        (1.25, "gemini-3.5-flash-lite", "input"), (0.4, None, None)]
    assert len(polls) == 2 and polls[0]["location"] == "europe-west1"


def test_google_setup_mistakes_are_explained(service_account, tmp_path):
    _, path = service_account

    def run(table=TABLE, credentials=path, handler=lambda r: httpx.Response(500)):
        list(fetch_google_costs(_mock(handler), table, credentials, ["Vertex AI"], date(2026, 12, 1),
                                today=date(2026, 12, 24)))

    for bad in ("billing.table", "a.b.c` WHERE 1=1; DROP TABLE `x", ""):
        with pytest.raises(GoogleBillingError, match="BILLING_TABLE"):
            run(table=bad)
    with pytest.raises(GoogleBillingError, match="BILLING_CREDENTIALS"):
        run(credentials=str(tmp_path / "missing.json"))
    with pytest.raises(GoogleBillingError, match="refused the service account key"):
        run(handler=lambda r: httpx.Response(400, json={}))
    denied = {"error": {"message": "Access Denied: Table acme"}}
    with pytest.raises(GoogleBillingError, match="Access Denied"):
        run(handler=lambda r: httpx.Response(200, json={"access_token": "t"}) if "oauth2" in r.url.host
            else httpx.Response(403, json=denied))


# ---- explaining a gap ------------------------------------------------------------------------------------
def test_reconciliation_shows_where_the_gap_is(session):
    day, older = _yesterday(), _yesterday() - timedelta(days=1)
    at = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    big = {"input_tokens": 1_000_000, "output_tokens": 100_000}
    ingest_events(session, [
        EventIn(provider="google", model="gemini-3.1-pro-preview", timestamp=at, **big),  # $2 + $1.20
        EventIn(provider="google", model="gemini-3.5-flash-lite", timestamp=at, **big),  # $0.30 + $0.25
        EventIn(provider="google", model="gemini-3.1-pro-preview", timestamp=at - timedelta(days=1), **big),
        EventIn(provider="openai", model="gpt-4o", timestamp=at, **big)])

    def bill(item, usd, model=None, token_type=None, key=None, day=day, provider="google"):
        return BilledCost(provider=provider, day=day, line_item=item, amount_usd=usd, model=model,
                          token_type=token_type, api_key_id=key)

    session.add_all([
        bill("pro in", 2.0, "gemini-3.1-pro", "input", "k1"), bill("pro out", 1.2, "gemini-3.1-pro", "output", "k1"),
        bill("lite in", 0.6, "gemini-3.5-flash-lite", "input", "k2"),
        bill("lite out", 0.25, "gemini-3.5-flash-lite", "output", "k2"),
        bill("Vertex AI: Grounding with Google Search [k2]", 0.7, key="k2"),
        bill("total", 3.2, day=older),  # a day with only a total has nothing to break down
        bill("total", 3.5, provider="openai")])
    session.commit()
    items = {i["provider"]: i for i in reconcile(session, 7)["items"]}
    assert items["openai"]["detail"] is None
    assert (items["google"]["estimated_usd"], items["google"]["billed_usd"]) == (6.95, 7.95)
    assert items["google"]["detail"] == {
        "days": 1,
        "models": [
            {"model": "gemini-3.5-flash-lite", "estimated_usd": 0.55, "billed_usd": 0.85, "delta_usd": 0.3},
            {"model": "gemini-3.1-pro-preview", "estimated_usd": 3.2, "billed_usd": 3.2, "delta_usd": 0.0}],
        "token_types": [{"token_type": "input", "estimated_usd": 2.3, "billed_usd": 2.6, "delta_usd": 0.3},
                        {"token_type": "output", "estimated_usd": 1.45, "billed_usd": 1.45, "delta_usd": 0.0}],
        "other_charges_usd": 0.7,
        "other_charges": [{"name": "Vertex AI: Grounding with Google Search", "billed_usd": 0.7}],
        "api_keys": [{"api_key_id": "k1", "billed_usd": 3.2}, {"api_key_id": "k2", "billed_usd": 1.55}]}


def test_demo_google_gap_is_explained_by_grounding(session):
    from burnrate.seed import generate

    generate(session, days=10, scale=0.3)
    google = next(i for i in reconcile(session, 7)["items"] if i["provider"] == "google")
    assert google["status"] == "investigate"
    assert google["detail"]["other_charges_usd"] == pytest.approx(google["delta_usd"], rel=0.25)
