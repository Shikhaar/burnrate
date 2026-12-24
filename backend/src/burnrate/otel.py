"""Map OTLP/JSON telemetry to usage events: GenAI spans, and what coding agents report about themselves.

Spans follow the OpenTelemetry GenAI semantic conventions. Recognized span attributes (older names that
instrumentations still emit are accepted too):
  gen_ai.provider.name / gen_ai.system         -> provider
  gen_ai.response.model / gen_ai.request.model -> model
  gen_ai.operation.name                        -> operation
  gen_ai.usage.input_tokens / output_tokens    -> tokens
  gen_ai.usage.cache_read.input_tokens / cache_write.input_tokens (formerly cache_creation)
  gen_ai.usage.reasoning.output_tokens         -> reasoning tokens (part of output)
  burnrate.project / feature / team / customer_id, deployment.environment -> attribution

One model call must become exactly one event. The conventions also define spans *around* model calls,
and an `invoke_agent` span repeats the summed tokens of the calls inside it, so counting both would
double the cost. Only model calls are counted; see `spans_to_events` for the one exception.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import ValidationError

from burnrate.schemas import EventIn, IngestError

PROVIDER_ALIASES = {"az.ai.openai": "openai", "azure.ai.openai": "openai", "gcp.gemini": "google",
                    "gcp.vertex_ai": "google", "gcp.gen_ai": "google", "aws.bedrock": "bedrock",
                    "gemini": "google", "mistral_ai": "mistral"}

AGENT_OPERATION = "invoke_agent"
# Operations that aren't a model call. Any model call they lead to has a span of its own.
NOT_MODEL_CALLS = {
    "create_agent", "invoke_workflow", "invoke_runner", "plan", "execute_tool", "retrieval", "fetch_response",
    "user_speech", "create_memory", "create_memory_store", "delete_memory", "delete_memory_store",
    "search_memory", "update_memory", "upsert_memory",
}


def _attr_value(v: dict):
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            return int(v[k]) if k == "intValue" else v[k]
    return None


def _attrs(items: list[dict]) -> dict:
    return {a["key"]: _attr_value(a.get("value") or {}) for a in items or [] if isinstance(a, dict) and "key" in a}


def _int(v) -> int:
    return int(float(v)) if v not in (None, "") else 0


# Per-span/datapoint problems we report and skip, instead of failing the whole export.
BAD_INPUT = (ValidationError, ValueError, TypeError, KeyError, OverflowError)


def _no_traces(_: set[str]) -> set[str]:
    return set()


def spans_to_events(
    payload: dict, counted_traces: Callable[[set[str]], set[str]] = _no_traces
) -> tuple[list[EventIn], list[IngestError]]:
    """Usage events for the model calls in an OTLP trace export.

    Some frameworks report only the agent run and not its model calls. Such an `invoke_agent` span is
    the only record of that spend, so it is kept when its trace has no model calls of its own, neither
    in this export nor, as `counted_traces` answers for a set of trace ids, stored from an earlier one.
    (An agent span ends after the calls inside it, so those are exported first or alongside it.)
    """
    calls: list[EventIn] = []
    agents: list[EventIn] = []
    errors: list[IngestError] = []
    idx = -1
    for rs in payload.get("resourceSpans", []):
        resource = _attrs(rs.get("resource", {}).get("attributes", []))
        for ss in rs.get("scopeSpans", []):
            for span in ss.get("spans", []):
                idx += 1
                try:
                    event = _span_to_event(span, resource)
                except BAD_INPUT as e:
                    errors.append(IngestError(index=idx, error=_describe(e)))
                    continue
                if event is not None:
                    (agents if event.operation == AGENT_OPERATION else calls).append(event)

    agents = [e for e in agents if e.input_tokens or e.cached_input_tokens or e.cache_write_tokens or e.output_tokens]
    if agents:
        counted = {e.trace_id for e in calls}
        counted |= counted_traces({e.trace_id for e in agents if e.trace_id} - counted)
        calls += [e for e in agents if e.trace_id not in counted]
    return calls, errors


def _describe(e: Exception) -> str:
    if isinstance(e, ValidationError):
        return str(e.errors()[0]["msg"])
    return f"{type(e).__name__}: {e}"


def _span_to_event(span: dict, resource: dict) -> EventIn | None:
    a = {**resource, **_attrs(span.get("attributes", []))}
    provider = a.get("gen_ai.provider.name") or a.get("gen_ai.system")
    if not provider:
        return None  # not a GenAI span
    operation = str(a.get("gen_ai.operation.name") or "chat")
    if operation in NOT_MODEL_CALLS:
        return None
    provider = PROVIDER_ALIASES.get(str(provider).lower(), str(provider).lower())
    # Current names first, then the older prompt/completion names some instrumentations still emit.
    input_total = _int(a.get("gen_ai.usage.input_tokens") or a.get("gen_ai.usage.prompt_tokens"))
    output = _int(a.get("gen_ai.usage.output_tokens") or a.get("gen_ai.usage.completion_tokens"))
    cache_read = _int(a.get("gen_ai.usage.cache_read_input_tokens") or a.get("gen_ai.usage.cache_read.input_tokens"))
    cache_write = _int(a.get("gen_ai.usage.cache_write.input_tokens")
                       or a.get("gen_ai.usage.cache_creation.input_tokens")
                       or a.get("gen_ai.usage.cache_creation_input_tokens"))
    reasoning = _int(a.get("gen_ai.usage.reasoning.output_tokens"))
    start_ns = _int(span.get("startTimeUnixNano"))
    end_ns = _int(span.get("endTimeUnixNano"))
    status_code = (span.get("status") or {}).get("code")
    trace_id, span_id = span.get("traceId"), span.get("spanId")
    return EventIn(
        request_id=a.get("gen_ai.response.id") or (f"otel:{trace_id}:{span_id}" if trace_id and span_id else None),
        timestamp=datetime.fromtimestamp(start_ns / 1e9, UTC) if start_ns else None,
        provider=provider,
        model=a.get("gen_ai.response.model") or a.get("gen_ai.request.model") or "unknown",
        operation=operation,
        project=a.get("burnrate.project") or a.get("service.name") or "default",
        feature=a.get("burnrate.feature"),
        team=a.get("burnrate.team"),
        environment=a.get("deployment.environment.name") or a.get("deployment.environment") or "production",
        customer_id=a.get("burnrate.customer_id"),
        user_id=a.get("user.id") or a.get("enduser.id"),
        trace_id=trace_id,
        # OTel input_tokens is the full prompt; split out cache reads/writes.
        input_tokens=max(0, input_total - cache_read - cache_write),
        cached_input_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=output,
        reasoning_tokens=reasoning,
        latency_ms=(end_ns - start_ns) // 1_000_000 if start_ns and end_ns else None,
        status="error" if status_code in (2, "STATUS_CODE_ERROR") else "success",
    )


# ---- Claude Code (coding-agent) metrics --------------------------------------------------------
# Claude Code exports delta counters `claude_code.token.usage` (attribute `type` = input | output |
# cacheRead | cacheCreation) and `claude_code.cost.usage` (USD), tagged with model, session and user.
# Datapoints sharing (time, session, model, user, query_source) are folded into one usage event.

TOKEN_METRIC = "claude_code.token.usage"
COST_METRIC = "claude_code.cost.usage"
TOKEN_FIELDS = {"input": "input_tokens", "output": "output_tokens", "cacheRead": "cached_input_tokens",
                "cacheCreation": "cache_write_tokens"}
CUMULATIVE = 2


def _number(dp: dict) -> float:
    return float(dp.get("asDouble", dp.get("asInt", 0)) or 0)


def metrics_to_events(payload: dict) -> tuple[list[EventIn], list[IngestError]]:
    groups: dict[tuple, dict] = {}
    errors: list[IngestError] = []
    for rs in payload.get("resourceMetrics", []):
        resource = _attrs(rs.get("resource", {}).get("attributes", []))
        for sm in rs.get("scopeMetrics", []):
            for metric in sm.get("metrics", []):
                name = metric.get("name")
                if name not in (TOKEN_METRIC, COST_METRIC):
                    continue
                agg = metric.get("sum") or {}
                if agg.get("aggregationTemporality") == CUMULATIVE:
                    errors.append(IngestError(index=-1, error=f"{name}: cumulative temporality is not supported; "
                                              "set OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta"))
                    continue
                for i, dp in enumerate(agg.get("dataPoints", [])):
                    try:
                        a = {**resource, **_attrs(dp.get("attributes", []))}
                        value = _number(dp)
                        user = a.get("user.email") or a.get("user.account_uuid") or a.get("user.id")
                        key = (dp.get("timeUnixNano"), a.get("session.id"), a.get("model"), user,
                               a.get("query_source"))
                    except BAD_INPUT as e:
                        errors.append(IngestError(index=i, error=f"{name}: {_describe(e)}"))
                        continue
                    g = groups.setdefault(key, {"attrs": a, "tokens": {}, "cost": 0.0})
                    if name == TOKEN_METRIC and a.get("type") in TOKEN_FIELDS:
                        field = TOKEN_FIELDS[a["type"]]
                        g["tokens"][field] = g["tokens"].get(field, 0) + int(value)
                    elif name == COST_METRIC:
                        g["cost"] += value

    events: list[EventIn] = []
    for (ts_ns, session, model, user, source), g in groups.items():
        a = g["attrs"]
        try:
            events.append(EventIn(
                # Hashed so long session ids / emails can't be truncated into collisions.
                request_id="cc:" + hashlib.sha256(f"{session}|{model}|{ts_ns}|{source}|{user}".encode()).hexdigest(),
                timestamp=datetime.fromtimestamp(_int(ts_ns) / 1e9, UTC) if ts_ns else None,
                provider="anthropic",
                model=model or "unknown",
                operation="coding_agent",
                project=a.get("burnrate.project") or "claude-code",
                feature=f"claude-code:{source}" if source else "claude-code",
                team=a.get("burnrate.team") or a.get("team"),
                environment=a.get("deployment.environment") or "development",
                user_id=user,
                trace_id=(session or "")[:64] or None,
                provider_reported_cost_usd=round(g["cost"], 8) if g["cost"] else None,
                attributes={k: a[k] for k in ("service.name", "terminal.type", "app.version") if a.get(k)},
                **g["tokens"],
            ))
        except BAD_INPUT as e:
            errors.append(IngestError(index=-1, error=_describe(e)))
    return events, errors


# ---- Codex and Gemini CLI (coding-agent) log events ----------------------------------------------
# Both report one log event per model response. Signed in with a subscription, a response costs nothing
# extra, so it is stored at $0 under a provider of its own: the tokens stay visible, without inventing
# spend or upsetting the comparison with the API bill.

CODEX_EVENT = "codex.sse_event"
GEMINI_CLI_EVENT = "gemini_cli.api_response"
CODEX_PLAN_PROVIDER = "chatgpt"
GEMINI_PLAN_PROVIDER = "gemini-code-assist"
GEMINI_PLAN_LOGINS = {"oauth-personal", "cloud-shell"}
SUBSCRIPTION_PROVIDERS = {CODEX_PLAN_PROVIDER, GEMINI_PLAN_PROVIDER}


def logs_to_events(payload: dict) -> tuple[list[EventIn], list[IngestError]]:
    events: list[EventIn] = []
    errors: list[IngestError] = []
    idx = -1
    for rl in payload.get("resourceLogs", []):
        resource = _attrs(rl.get("resource", {}).get("attributes", []))
        for sl in rl.get("scopeLogs", []):
            for record in sl.get("logRecords", []):
                idx += 1
                try:
                    a = {**resource, **_attrs(record.get("attributes", []))}
                    name = a.get("event.name")
                    if name == CODEX_EVENT and a.get("event.kind") == "response.completed":
                        events.append(_codex_event(a, record))
                    elif name == GEMINI_CLI_EVENT:
                        events.append(_gemini_cli_event(a, record))
                except BAD_INPUT as e:
                    errors.append(IngestError(index=idx, error=_describe(e)))
    return events, errors


def _codex_event(a: dict, record: dict) -> EventIn:
    prompt, cached = _int(a.get("input_token_count")), _int(a.get("cached_token_count"))
    written = _int(a.get("cache_write_token_count"))
    return _agent_log_event(
        a, record, tool="codex", session=a.get("conversation.id"),
        provider="openai", plan=CODEX_PLAN_PROVIDER if str(a.get("auth_mode")).lower() == "chatgpt" else None,
        input_tokens=max(0, prompt - cached - written), cached_input_tokens=cached, cache_write_tokens=written,
        output_tokens=_int(a.get("output_token_count")), reasoning_tokens=_int(a.get("reasoning_token_count")),
    )


def _gemini_cli_event(a: dict, record: dict) -> EventIn:
    prompt, cached = _int(a.get("input_token_count")), _int(a.get("cached_content_token_count"))
    thoughts = _int(a.get("thoughts_token_count"))
    return _agent_log_event(
        a, record, tool="gemini-cli", session=a.get("session.id"),
        provider="google", plan=GEMINI_PLAN_PROVIDER if a.get("auth_type") in GEMINI_PLAN_LOGINS else None,
        # Gemini counts tool-result prompts and thinking apart from the prompt and the answer.
        input_tokens=max(0, prompt - cached) + _int(a.get("tool_token_count")), cached_input_tokens=cached,
        output_tokens=_int(a.get("output_token_count")) + thoughts, reasoning_tokens=thoughts,
        latency_ms=_int(a.get("duration_ms")) or None,
    )


def _agent_log_event(a: dict, record: dict, *, tool: str, session: str | None, provider: str, plan: str | None,
                     **usage) -> EventIn:
    stamp = a.get("event.timestamp")
    if stamp:
        ts = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    else:
        ns = _int(record.get("timeUnixNano") or record.get("observedTimeUnixNano"))
        ts = datetime.fromtimestamp(ns / 1e9, UTC) if ns else None
    identity = "|".join(str(v) for v in (session, stamp or ts, a.get("model"), *sorted(usage.items())))
    return EventIn(
        request_id=f"{tool}:{hashlib.sha256(identity.encode()).hexdigest()}" if session and ts else None,
        timestamp=ts,
        provider=plan or provider,
        model=a.get("model") or "unknown",
        operation="coding_agent",
        project=a.get("burnrate.project") or tool,
        feature=tool,
        team=a.get("burnrate.team") or a.get("team"),
        environment=a.get("deployment.environment") or "development",
        user_id=a.get("user.email") or a.get("user.account_id"),
        trace_id=(session or "")[:64] or None,
        provider_reported_cost_usd=0.0 if plan else None,
        attributes={k: a[k] for k in ("app.version", "terminal.type", "auth_mode", "auth_type") if a.get(k)},
        **usage,
    )
