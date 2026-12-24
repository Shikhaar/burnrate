from datetime import date

import httpx
import pytest

from burnrate.config import get_settings
from burnrate.connectors import sync_billing
from burnrate.models import BilledCost


def test_anthropic_keys_without_analytics_use_the_older_cost_report(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "anthropic_admin_key", "sk-ant-admin-test")
    pages = {
        None: {"data": [{"starting_at": "2026-10-01T00:00:00Z", "results": [
            {"amount": "1234.5", "currency": "USD", "description": "Sonnet input"}]}],
            "has_more": True, "next_page": "p2"},
        "p2": {"data": [{"starting_at": "2026-10-02T00:00:00Z", "results": [
            {"amount": "100", "currency": "USD", "description": "Sonnet input"}]}],
            "has_more": False, "next_page": None},
    }

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == "sk-ant-admin-test"
        if req.url.path.endswith("/analytics/cost"):
            return httpx.Response(403, json={"type": "error"})
        assert req.url.path == "/v1/organizations/cost_report"
        return httpx.Response(200, json=pages[req.url.params.get("page")])

    n = sync_billing(session, "anthropic", date(2026, 10, 1), httpx.Client(transport=httpx.MockTransport(handler)))
    assert n == 2
    rows = {r.day: r.amount_usd for r in session.query(BilledCost)}
    assert rows[date(2026, 10, 1)] == pytest.approx(12.345)
    assert rows[date(2026, 10, 2)] == pytest.approx(1.0)


def test_openai_costs_upserts(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "openai_admin_key", "sk-admin-test")
    amount = {"v": 3.0}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"start_time": 1790812800, "results": [
            {"amount": {"value": amount["v"], "currency": "usd"}, "line_item": "gpt-4o, input"}]}],
            "has_more": False})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sync_billing(session, "openai", date(2026, 10, 1), client)
    amount["v"] = 5.0
    sync_billing(session, "openai", date(2026, 10, 1), httpx.Client(transport=httpx.MockTransport(handler)))
    rows = session.query(BilledCost).all()
    assert len(rows) == 1 and rows[0].amount_usd == pytest.approx(5.0)


# ---- Coding-tool usage connectors -------------------------------------------------------------------
def _cursor_item(ts="1793000000000", **kw):
    return {"timestamp": ts, "userEmail": "dev@acme.io", "model": "claude-4.5-sonnet-thinking",
            "kind": "Usage-based", "maxMode": False, "requestsCosts": 1.4, "isTokenBasedCall": True,
            "isChargeable": True, "isHeadless": False,
            "tokenUsage": {"inputTokens": 1200, "outputTokens": 300, "cacheWriteTokens": 50,
                           "cacheReadTokens": 9000, "totalCents": 4.2},
            "chargedCents": 5.0, **kw}


def test_cursor_usage_events_paginate_and_are_idempotent(session, monkeypatch):
    from burnrate.connectors import sync_usage
    from burnrate.models import EventCost, UsageEvent

    monkeypatch.setattr(get_settings(), "cursor_admin_key", "key_cursor")
    pages = {
        1: [_cursor_item(), _cursor_item(ts="1793000001000", cloudAgentId="bc-1", chargedCents=None)],
        2: [_cursor_item(ts="1793000002000", kind="Included in Business", tokenUsage=None, chargedCents=0,
                         isTokenBasedCall=False, prNumber=42, repo="github.com/acme/api")],
    }
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        import base64
        import json

        assert req.method == "POST"
        assert req.headers["authorization"] == "Basic " + base64.b64encode(b"key_cursor:").decode()
        body = json.loads(req.content)
        bodies.append(body)
        return httpx.Response(200, json={"usageEvents": pages[body["page"]],
                                         "pagination": {"hasNextPage": body["page"] == 1}})

    def run():
        return sync_usage(session, "cursor", date(2026, 10, 1), httpx.Client(transport=httpx.MockTransport(handler)))

    first = run()
    assert (first.accepted, first.duplicates) == (3, 0)
    assert bodies[0]["pageSize"] == 1000 and bodies[0]["startDate"] == 1790812800000
    again = run()
    assert (again.accepted, again.duplicates) == (0, 3)

    events = {e.feature: e for e in session.query(UsageEvent)}
    main = events["cursor"]
    assert main.provider == "cursor" and main.model == "claude-4.5-sonnet-thinking" and main.user_id == "dev@acme.io"
    assert (main.input_tokens, main.cached_input_tokens, main.cache_write_tokens, main.output_tokens) == \
        (1200, 9000, 50, 300)
    assert main.source == "cursor" and main.operation == "coding_agent"
    assert main.attributes["kind"] == "Usage-based"
    costs = {c.event_id: c for c in session.query(EventCost)}
    assert costs[main.id].method == "provider_reported" and costs[main.id].total_cost_usd == pytest.approx(0.05)
    # No chargedCents: fall back to the model cost. Included bugbot request: tokens unknown, $0.
    assert costs[events["cursor:cloud-agent"].id].total_cost_usd == pytest.approx(0.042)
    assert costs[events["cursor:bugbot"].id].total_cost_usd == 0
    assert events["cursor:bugbot"].attributes["repo"] == "github.com/acme/api"


def test_copilot_billing_usage_keeps_finished_copilot_days(session, monkeypatch):
    from burnrate.connectors import copilot, sync_usage
    from burnrate.models import EventCost, UsageEvent

    monkeypatch.setattr(get_settings(), "github_token", "ghp_test")
    monkeypatch.setattr(get_settings(), "github_org", "Acme")
    real_fetch = copilot.fetch_copilot_events
    monkeypatch.setattr("burnrate.connectors.fetch_copilot_events",
                        lambda *a, **kw: real_fetch(*a, today=date(2026, 11, 2), **kw))
    months = []

    def item(day, sku, net, gross=None, product="Copilot", qty=1):
        return {"date": f"{day}T00:00:00Z", "product": product, "sku": sku, "quantity": qty, "unitType": "units",
                "pricePerUnit": 0.04, "grossAmount": gross if gross is not None else net, "discountAmount": 0,
                "netAmount": net, "organizationName": "Acme"}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer ghp_test"
        if req.url.path == "/organizations/Acme/settings/billing/ai_credit/usage":
            return httpx.Response(404)  # this organization has no per-model report
        assert req.url.path == "/organizations/Acme/settings/billing/usage"
        months.append((req.url.params["year"], req.url.params["month"]))
        if req.url.params["month"] == "10":
            return httpx.Response(200, json={"usageItems": [
                item("2026-09-30", "Copilot Business", 99),  # before the start date
                item("2026-10-31", "Copilot Business", 12.67),
                item("2026-10-31", "Copilot Premium Request", 2.0, gross=6.0, qty=150),
                item("2026-10-31", "Copilot Premium Request", 1.0, gross=1.0, qty=25),  # second repo row
                item("2026-10-31", "Actions Linux", 4.0, product="Actions"),
            ]})
        return httpx.Response(200, json={"usageItems": [
            item("2026-11-01", "Copilot Business", 12.67),
            item("2026-11-02", "Copilot Business", 3.0),  # today: incomplete, skipped
        ]})

    result = sync_usage(session, "copilot", date(2026, 10, 1), httpx.Client(transport=httpx.MockTransport(handler)))
    assert months == [("2026", "10"), ("2026", "11")]
    assert result.accepted == 3

    rows = {(e.day, e.model): e for e in session.query(UsageEvent)}
    assert set(rows) == {(date(2026, 10, 31), "copilot business"), (date(2026, 10, 31), "copilot premium request"),
                         (date(2026, 11, 1), "copilot business")}
    premium = rows[(date(2026, 10, 31), "copilot premium request")]
    assert premium.provider == "github-copilot" and premium.operation == "premium_requests"
    assert premium.attributes["quantity"] == 175 and premium.attributes["gross_amount_usd"] == pytest.approx(7.0)
    cost = session.get(EventCost, premium.id)
    assert cost.total_cost_usd == pytest.approx(3.0) and cost.method == "provider_reported"


def test_copilot_ai_credits_are_split_by_model_and_never_counted_twice(session, monkeypatch):
    from burnrate.connectors import copilot, sync_usage
    from burnrate.models import EventCost, UsageEvent

    monkeypatch.setattr(get_settings(), "github_token", "ghp_test")
    monkeypatch.setattr(get_settings(), "github_org", "Acme")
    clock = {"today": date(2026, 11, 2)}
    real_fetch = copilot.fetch_copilot_events
    monkeypatch.setattr("burnrate.connectors.fetch_copilot_events",
                        lambda *a, **kw: real_fetch(*a, today=clock["today"], **kw))
    by_model = {"available": False}
    asked = []

    def total(day, net):
        return {"date": f"{day}T00:00:00Z", "product": "Copilot", "sku": "Copilot AI Credits", "quantity": net * 100,
                "unitType": "credits", "grossAmount": net, "netAmount": net}

    def model_row(model, net, **tokens):
        return {"product": "Copilot", "sku": "Copilot AI Credits", "model": model, "unitType": "credits",
                "pricePerUnit": 0.01, "grossQuantity": net * 100, "grossAmount": net, "discountQuantity": 0,
                "discountAmount": 0.0, "netQuantity": net * 100, "netAmount": net, **tokens}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/billing/usage"):
            return httpx.Response(200, json={"usageItems": [
                total("2026-11-01", 5.0), total("2026-11-02", 7.0), total("2026-11-03", 2.0)]})
        if not by_model["available"]:
            return httpx.Response(404)
        assert req.headers["x-github-api-version"] == "2026-03-10"
        day = tuple(int(req.url.params[k]) for k in ("year", "month", "day"))
        asked.append(day)
        if day == (2026, 11, 3):
            return httpx.Response(200, json={"usageItems": []})  # nothing by model yet: keep the total
        return httpx.Response(200, json={"usageItems": [
            model_row("GPT-6.2 Sol", 4.0, tokenInput=3_000_000_000, tokenOutput=120, tokenImageInput=10,
                      tokenCacheRead=80, tokenCacheWrite=20),
            model_row("Claude Opus 5.6", 3.0, tokenInput=300, tokenOutput=50)]})

    def run():
        return sync_usage(session, "copilot", date(2026, 11, 1),
                          httpx.Client(transport=httpx.MockTransport(handler)))

    def spend():
        out = {}
        for e, c in session.query(UsageEvent, EventCost).join(EventCost, EventCost.event_id == UsageEvent.id):
            out[(e.day.day, e.model)] = out.get((e.day.day, e.model), 0) + c.total_cost_usd
        return out

    assert run().accepted == 1 and spend() == {(1, "copilot ai credits"): 5.0}

    # The report becomes available: the day already stored as a total keeps it, new days are split.
    by_model["available"] = True
    clock["today"] = date(2026, 11, 4)
    run()
    assert asked == [(2026, 11, 2), (2026, 11, 3)]
    expected = {(1, "copilot ai credits"): 5.0, (2, "gpt-6.2 sol"): 4.0, (2, "claude opus 5.6"): 3.0,
                (3, "copilot ai credits"): 2.0}
    assert spend() == expected
    sol = session.query(UsageEvent).filter(UsageEvent.model == "gpt-6.2 sol").order_by(UsageEvent.id).all()
    assert sum(e.input_tokens for e in sol) == 3_000_000_010 and len(sol) == 2  # more than one row can hold
    assert (sol[0].cached_input_tokens, sol[0].cache_write_tokens, sol[0].output_tokens) == (80, 20, 120)
    assert sol[0].operation == "ai_credits"

    # Losing the report again must not bring the total back for a day that was split.
    by_model["available"] = False
    run()
    assert spend() == expected


def test_usage_sync_requires_configuration(session, monkeypatch):
    from burnrate.connectors import sync_usage

    monkeypatch.setattr(get_settings(), "github_token", "")
    with pytest.raises(SystemExit, match="BURNRATE_GITHUB_TOKEN"):
        sync_usage(session, "copilot", date(2026, 10, 1))


def test_reconciliation_skips_tools_billed_at_source(session, monkeypatch):
    from burnrate.schemas import EventIn
    from burnrate.services.ingest import ingest_events
    from burnrate.services.reconciliation import reconcile

    ingest_events(session, [EventIn(provider="cursor", model="gpt-5", provider_reported_cost_usd=1.0),
                            EventIn(provider="openai", model="gpt-4o", input_tokens=1000)], source="cursor")
    providers = {i["provider"] for i in reconcile(session, 7)["items"]}
    assert providers == {"openai"}


class OpenRouter:
    """A stand-in for OpenRouter's API: two keys in two workspaces, and an account total that can hold more."""

    def __init__(self):
        self.keys = [{"hash": "a" * 64, "name": "shop", "in": "w1"},
                     {"hash": "b" * 64, "name": "support bot", "in": "w2"}]
        self.workspaces = True  # False: a key that may not list them
        self.rows = []  # (key hash or None for a key that no longer exists, row)

    def add(self, key, day, model, usage, prompt=1000, cached=400, out=50, byok=0.0, requests=3):
        self.rows.append((key and key * 64, {
            "date": f"{day} 00:00:00", "model": model, "model_permaslug": f"{model}-20260101",
            "endpoint_id": f"ep-{model}", "provider_name": "Anthropic", "usage": usage, "byok_usage_inference": byok,
            "requests": requests, "prompt_tokens": prompt, "completion_tokens": out, "reasoning_tokens": 20,
            "cached_tokens": cached}))

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer sk-or-test" and req.method == "GET"
        offset = int(req.url.params.get("offset", 0))
        if req.url.path == "/api/v1/workspaces":
            page = [{"id": w} for w in ("w1", "w2")][offset:offset + 1]
            return httpx.Response(200, json={"data": page}) if self.workspaces else httpx.Response(403)
        if req.url.path == "/api/v1/keys":
            assert req.url.params["include_disabled"] == req.url.params["include_expired"] == "true"
            workspace = req.url.params.get("workspace_id", "w1")  # the default one, unless told otherwise
            page = [k for k in self.keys if k["in"] == workspace][offset:offset + 1]
            return httpx.Response(200, json={"data": page})
        assert req.url.path == "/api/v1/activity"
        wanted = req.url.params.get("api_key_hash")
        return httpx.Response(200, json={"data": [r for k, r in self.rows if wanted in (None, k)]})


@pytest.fixture
def openrouter(monkeypatch):
    monkeypatch.setattr(get_settings(), "openrouter_key", "sk-or-test")
    return OpenRouter()


def _openrouter_sync(session, server, today=date(2026, 12, 3)):
    from burnrate.connectors import openrouter as module
    from burnrate.connectors import sync_usage

    real = module.fetch_openrouter_events
    with pytest.MonkeyPatch.context() as m:
        m.setattr("burnrate.connectors.fetch_openrouter_events", lambda *a, **kw: real(*a, today=today, **kw))
        return sync_usage(session, "openrouter", date(2026, 12, 1), httpx.Client(transport=httpx.MockTransport(server)))


def _openrouter_spend(session):
    from burnrate.models import EventCost, UsageEvent

    out = {}
    for e, c in session.query(UsageEvent, EventCost).join(EventCost, EventCost.event_id == UsageEvent.id):
        k = (e.day.day, e.project, e.model)
        out[k] = round(out.get(k, 0) + c.total_cost_usd, 6)
    return out


def test_openrouter_splits_spend_by_key_and_keeps_the_rest(session, openrouter):
    from burnrate.models import EventCost, UsageEvent
    from burnrate.services.reconciliation import reconcile

    openrouter.add("a", "2026-12-01", "anthropic/claude-opus-5.6", 1.5)
    openrouter.add("b", "2026-12-01", "anthropic/claude-opus-5.6", 0.5, cached=5000)  # more cached than prompt
    openrouter.add("b", "2026-12-02", "openai/gpt-6-sol", 0.01, byok=0.2, out=3_000_000_000)
    openrouter.add(None, "2026-12-01", "anthropic/claude-opus-5.6", 0.25, prompt=70, cached=0, out=7, requests=1)
    openrouter.add("a", "2026-11-30", "openai/gpt-6-sol", 9)  # before the start
    openrouter.add("a", "2026-12-03", "openai/gpt-6-sol", 9)  # today isn't finished

    assert _openrouter_sync(session, openrouter).rejected == 0
    expected = {(1, "shop", "anthropic/claude-opus-5.6"): 1.5, (1, "support bot", "anthropic/claude-opus-5.6"): 0.5,
                (1, "openrouter", "anthropic/claude-opus-5.6"): 0.25, (2, "support bot", "openai/gpt-6-sol"): 0.21}
    assert _openrouter_spend(session) == expected

    shop = session.query(UsageEvent).filter_by(project="shop").one()
    assert (shop.input_tokens, shop.cached_input_tokens) == (600, 400)
    assert (shop.output_tokens, shop.reasoning_tokens) == (50, 20)
    assert shop.attributes["requests"] == 3 and shop.provider == "openrouter"
    assert session.get(EventCost, shop.id).method == "provider_reported"
    rest = session.query(UsageEvent).filter_by(project="openrouter").one()
    assert (rest.input_tokens, rest.output_tokens, rest.attributes["requests"]) == (70, 7, 1)
    big = session.query(UsageEvent).filter_by(model="openai/gpt-6-sol").all()
    assert len(big) == 2 and sum(e.output_tokens for e in big) == 3_000_000_000  # more than one row can hold
    assert "openrouter" not in {p["provider"] for p in reconcile(session, 60)["items"]}


def test_openrouter_deleted_key_is_not_counted_twice(session, openrouter):
    openrouter.add("a", "2026-12-01", "openai/gpt-6-sol", 1.0)
    openrouter.add("b", "2026-12-01", "openai/gpt-6-sol", 2.0)
    _openrouter_sync(session, openrouter, today=date(2026, 12, 2))
    before = _openrouter_spend(session)
    openrouter.keys.pop()  # its spend is now only in the account's total
    openrouter.add(None, "2026-12-02", "openai/gpt-6-sol", 0.5)
    assert _openrouter_sync(session, openrouter).duplicates == 1
    assert _openrouter_spend(session) == {**before, (2, "openrouter", "openai/gpt-6-sol"): 0.5}


def test_openrouter_works_with_a_key_that_cannot_list_workspaces(session, openrouter):
    openrouter.workspaces = False
    openrouter.add("a", "2026-12-01", "openai/gpt-6-sol", 1.0)
    openrouter.add("b", "2026-12-01", "openai/gpt-6-sol", 2.0)  # in a workspace this key can't name
    _openrouter_sync(session, openrouter)
    assert _openrouter_spend(session) == {(1, "shop", "openai/gpt-6-sol"): 1.0,
                                          (1, "openrouter", "openai/gpt-6-sol"): 2.0}


def test_openrouter_explains_the_wrong_kind_of_key(session, openrouter):
    with pytest.raises(SystemExit, match="management key"):
        _openrouter_sync(session, lambda req: httpx.Response(403, json={"error": {"message": "no"}}))
