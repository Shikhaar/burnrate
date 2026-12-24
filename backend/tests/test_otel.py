"""OpenTelemetry ingestion: attribute names old and new, agent runs, and coding-agent log events."""

from datetime import UTC, datetime

import pytest

from burnrate.models import EventCost, UsageEvent
from burnrate.otel import logs_to_events, spans_to_events


def _attr(k, v):
    return {"key": k, "value": {"intValue": v} if isinstance(v, int) else {"stringValue": v}}


def _span(span_id, op="chat", trace="t1", **attrs):
    base = {"gen_ai.provider.name": "anthropic", "gen_ai.response.model": "claude-sonnet-5-6",
            "gen_ai.operation.name": op}
    now = int(datetime.now(UTC).timestamp() * 1e9)
    return {"traceId": trace, "spanId": span_id, "startTimeUnixNano": now, "endTimeUnixNano": now + 10**9,
            "attributes": [_attr(k, v) for k, v in {**base, **attrs}.items()]}


def _traces(*spans):
    return {"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"spans": list(spans)}]}]}


USAGE = {"gen_ai.usage.input_tokens": 10_000, "gen_ai.usage.output_tokens": 500}


@pytest.mark.parametrize("write_name", ["gen_ai.usage.cache_write.input_tokens",
                                        "gen_ai.usage.cache_creation.input_tokens",
                                        "gen_ai.usage.cache_creation_input_tokens"])
def test_cache_writes_are_split_out_under_every_name(write_name):
    span = _span("s1", **USAGE, **{write_name: 6_000, "gen_ai.usage.cache_read.input_tokens": 3_000,
                                   "gen_ai.usage.reasoning.output_tokens": 200})
    (e,), errors = spans_to_events(_traces(span))
    assert not errors
    assert (e.input_tokens, e.cached_input_tokens, e.cache_write_tokens) == (1_000, 3_000, 6_000)
    assert (e.output_tokens, e.reasoning_tokens) == (500, 200)


def test_an_agent_run_is_not_counted_on_top_of_its_calls():
    spans = [_span("s1", **USAGE), _span("s2", **USAGE), _span("tool", "execute_tool"),
             _span("wf", "invoke_workflow"),
             _span("agent", "invoke_agent", **{"gen_ai.usage.input_tokens": 20_000,
                                               "gen_ai.usage.output_tokens": 1_000})]
    events, errors = spans_to_events(_traces(*spans))
    assert not errors and [e.operation for e in events] == ["chat", "chat"]
    assert sum(e.input_tokens for e in events) == 20_000


def test_an_agent_run_with_no_calls_of_its_own_is_the_only_record_and_is_kept():
    events, _ = spans_to_events(_traces(_span("a1", "invoke_agent", trace="t1", **USAGE),
                                        _span("a2", "invoke_agent", trace="t2"),  # no usage reported
                                        _span("s1", trace="t3", **USAGE)))
    assert [(e.trace_id, e.operation) for e in events] == [("t3", "chat"), ("t1", "invoke_agent")]


def test_agent_span_exported_after_its_calls_is_not_double_counted(client, api_key, session):
    h = {"X-API-Key": api_key}
    url = "/v1/otlp/v1/traces"
    assert client.post(url, json=_traces(_span("s1", **USAGE)), headers=h).json()["accepted"] == 1
    late = _traces(_span("agent", "invoke_agent", **USAGE), _span("other", "invoke_agent", trace="t9", **USAGE))
    assert client.post(url, json=late, headers=h).json()["accepted"] == 1
    assert client.post(url, json=late, headers=h).json()["duplicates"] == 1  # a re-sent export
    assert {(e.trace_id, e.operation) for e in session.query(UsageEvent)} == {("t1", "chat"), ("t9", "invoke_agent")}


def test_mistral_and_google_provider_names_are_normalized():
    spans = [_span("s1", **{**USAGE, "gen_ai.provider.name": n}) for n in ("mistral_ai", "gcp.gen_ai", "gcp.gemini")]
    assert [e.provider for e in spans_to_events(_traces(*spans))[0]] == ["mistral", "google", "google"]


# ---- Codex and Gemini CLI -------------------------------------------------------------------------------
def _logs(*records):
    return {"resourceLogs": [{"resource": {"attributes": [_attr("service.name", "codex_cli_rs")]},
                              "scopeLogs": [{"logRecords": [
                                  {"attributes": [_attr(k, v) for k, v in r.items()]} for r in records]}]}]}


def _codex(**kw):
    # Codex sends the prompt and answer counts as strings.
    return {"event.name": "codex.sse_event", "event.kind": "response.completed",
            "event.timestamp": "2026-12-20T10:00:00.123Z", "conversation.id": "c1", "model": "gpt-6.2-sol",
            "auth_mode": "ApiKey", "user.email": "dev@acme.io", "input_token_count": "10000",
            "output_token_count": "700", "cached_token_count": 6000, "cache_write_token_count": 1000,
            "reasoning_token_count": 300, "app.version": "1.0", **kw}


def test_codex_responses_are_priced_per_engineer(client, api_key, session):
    payload = _logs(_codex(), _codex(**{"event.kind": "response.created"}), {"event.name": "codex.tool_result"},
                    _codex(**{"event.timestamp": "2026-12-20T10:01:00Z", "input_token_count": "lots"}))
    h = {"X-API-Key": api_key}
    r = client.post("/v1/otlp/v1/logs", json=payload, headers=h).json()
    assert (r["accepted"], r["rejected"]) == (1, 1)  # the malformed record is reported, not fatal
    assert client.post("/v1/otlp/v1/logs", json=payload, headers=h).json()["duplicates"] == 1
    e = session.query(UsageEvent).one()
    assert (e.provider, e.project, e.operation, e.user_id, e.trace_id) == \
        ("openai", "codex", "coding_agent", "dev@acme.io", "c1")
    assert (e.input_tokens, e.cached_input_tokens, e.cache_write_tokens, e.output_tokens, e.reasoning_tokens) == \
        (3000, 6000, 1000, 700, 300)
    cost = session.get(EventCost, e.id)
    assert cost.total_cost_usd == pytest.approx((3000 * 2 + 6000 * 0.1 + 1000 * 2.5 + 700 * 10) / 1e6)


def test_subscription_sign_ins_keep_tokens_but_cost_nothing(client, api_key, session):
    from burnrate.services.reconciliation import reconcile

    gemini = {"event.name": "gemini_cli.api_response", "event.timestamp": datetime.now(UTC).isoformat(),
              "session.id": "g1", "model": "gemini-4-carbon", "auth_type": "oauth-personal", "duration_ms": 900,
              "input_token_count": 5000, "output_token_count": 200, "cached_content_token_count": 1000,
              "thoughts_token_count": 50, "tool_token_count": 30}
    now = datetime.now(UTC).isoformat()
    client.post("/v1/otlp/v1/logs", headers={"X-API-Key": api_key},
                json=_logs(_codex(**{"auth_mode": "Chatgpt", "event.timestamp": now}), gemini,
                           {**gemini, "auth_type": "gemini-api-key", "session.id": "g2"}))
    rows = {e.provider: (e, c) for e, c in session.query(UsageEvent, EventCost)
            .join(EventCost, EventCost.event_id == UsageEvent.id)}
    assert set(rows) == {"chatgpt", "gemini-code-assist", "google"}
    assert rows["chatgpt"][1].total_cost_usd == 0 and rows["chatgpt"][1].method == "provider_reported"
    e, cost = rows["google"]
    assert (e.input_tokens, e.cached_input_tokens, e.output_tokens, e.reasoning_tokens, e.latency_ms) == \
        (4030, 1000, 250, 50, 900)
    assert cost.total_cost_usd == pytest.approx((4030 * 4 + 1000 * 0.2 + 250 * 20) / 1e6)
    # A subscription has no per-token bill, so there is nothing to reconcile it with.
    assert [i["provider"] for i in reconcile(session, 7)["items"]] == ["google"]


def test_unrelated_logs_are_ignored():
    assert logs_to_events(_logs({"event.name": "something.else"})) == ([], [])
    assert logs_to_events({}) == ([], [])
