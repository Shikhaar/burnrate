# Usage event schema

Every LLM call becomes one immutable **usage event**. Cost is never stored on the event itself —
it is derived into `event_costs` using the versioned price registry, so a pricing fix is a
`burnrate pricing` re-run, not a data migration.

| Field | Type | Notes |
|---|---|---|
| `request_id` | string? | Idempotency key. Re-sent events with the same id are counted as `duplicates`, not double-billed. The SDK uses the provider's response id when available. |
| `timestamp` | ISO-8601 | Defaults to receive time. Naive timestamps are treated as UTC. |
| `provider` | string | `openai`, `anthropic`, `google`, `mistral`, `bedrock`, ... (lower-cased) |
| `model` | string | Dated snapshots resolve to their base model (`gpt-4o-2024-08-06` → `gpt-4o`). Other suffixes are different models (`o3-mini` ≠ `o3`); unknown models are recorded as `unpriced`, or use `provider_reported_cost_usd` if sent. |
| `operation` | string | `chat`, `embeddings`, ... |
| `project`, `feature`, `team`, `environment`, `customer_id`, `user_id`, `trace_id` | string? | Attribution dimensions. Calls sharing a `trace_id` form one trace (an agent run, a request chain) on the Traces page. |
| `input_tokens` | int | **Uncached** prompt tokens. |
| `cached_input_tokens` | int | Prompt tokens read from cache. |
| `cache_write_tokens` | int | Prompt tokens written to cache, for providers that charge for it. |
| `cache_write_1h_tokens` | int | The part of `cache_write_tokens` written to a one-hour cache, which Anthropic charges more for. |
| `output_tokens` | int | Completion tokens **including** reasoning tokens. |
| `reasoning_tokens` | int | Informational subset of `output_tokens`. |
| `latency_ms`, `status` | | `status` ∈ `success`, `error`, `timeout`, `cancelled`. Failed calls are still priced: providers bill them. |
| `provider_reported_cost_usd` | float? | Used only when the model has no registry price. |
| `attributes` | object | Free-form metadata. Never put prompts here. |

## Provider normalization

| Provider | Raw usage | Burnrate |
|---|---|---|
| OpenAI (Chat Completions) | `prompt_tokens` includes cached; `prompt_tokens_details.cached_tokens`; `completion_tokens_details.reasoning_tokens` | `input = prompt − cached`, `cached_input = cached`, `output = completion_tokens` |
| OpenAI (Responses) | `input_tokens`, `input_tokens_details.cached_tokens`, `output_tokens_details.reasoning_tokens` | same as above |
| Anthropic | `input_tokens` already excludes cache; `cache_read_input_tokens`; `cache_creation_input_tokens` | 1:1. One-hour writes are only told apart in local Claude Code logs, or if you send `cache_write_1h_tokens` yourself |
| Gemini | `prompt_token_count` includes cached; `cached_content_token_count`; `thoughts_token_count` billed as output | `input = prompt − cached`, `output = candidates + thoughts` |
| OpenTelemetry GenAI | `gen_ai.usage.input_tokens` (full prompt), `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_write.input_tokens` (and their older names) | `input = total − reads − writes`. Only model calls count: tool spans are skipped, and an `invoke_agent` span is used only when its trace has no model calls, because its totals repeat theirs |
| Codex logs | `codex.sse_event` with `response.completed`: input includes cached | `input = input − cached`. Signed in with a ChatGPT plan: provider `chatgpt`, $0 |
| Gemini CLI logs | `gemini_cli.api_response`: thinking and tool-result tokens counted apart | `input = prompt − cached + tool results`, `output = answer + thoughts`. Signed in with a Google plan: provider `gemini-code-assist`, $0 |

## LiteLLM

`burnrate sync litellm` reads the proxy's `GET /spend/logs/v2`, one UTC day at a time.

| Burnrate | LiteLLM spend log |
|---|---|
| `request_id` | `litellm:` + `request_id` |
| `provider`, `model` | `custom_llm_provider` + `model` (the deployment that served the call). `openai`, `anthropic`, `gemini`, `mistral` and Gemini on `vertex_ai` map to Burnrate's priced providers; others (`azure`, `bedrock`, …) keep their name and LiteLLM's cost |
| tokens | `prompt_tokens` includes cache reads and writes, which are in `metadata.additional_usage_values`: `input = prompt − cache_read_input_tokens − cache_creation_input_tokens`; `output = completion_tokens`; reasoning from `metadata.usage_object` |
| `project` | `spend_logs_metadata.project`, else the virtual key's alias, else `litellm` |
| `feature` | `spend_logs_metadata.feature`, else `model_group` (the public model name clients asked for) |
| `team` | `spend_logs_metadata.team`, else the key's team alias, else `team_id` |
| `customer_id` | `spend_logs_metadata.customer_id`, else `end_user` |
| `user_id`, `environment` | `user`; `spend_logs_metadata.environment`, else `production` |
| `trace_id` | `session_id`, so a session's calls form one trace |
| `provider_reported_cost_usd` | `spend` (used only when Burnrate has no price for the model) |
| cache hits | `cache_hit = "True"` means LiteLLM answered from its own cache and the provider billed nothing: recorded with 0 tokens and $0, the counts kept in `attributes` |

## Langfuse

`burnrate sync langfuse` reads `GET /api/public/v2/observations` for `GENERATION` and `EMBEDDING`
observations (Langfuse Cloud, or self-hosted v4+). It requests usage, model, metadata and trace
fields only, never inputs or outputs.

| Burnrate | Langfuse observation |
|---|---|
| `request_id` | `langfuse:` + `id` |
| `provider`, `model` | Langfuse doesn't record the provider, so it's worked out from the model name (`gpt-*`, `o3`, `claude-*`, `gemini-*`, `mistral-*`, …) or a `provider/` prefix; `metadata.provider` overrides. Unknown providers keep Langfuse's `totalCost` |
| tokens | `usageDetails` buckets don't overlap: `input` already excludes cache. Cache reads: `input_cached_tokens` / `cache_read_input_tokens`; writes: `cache_creation_input_tokens`; other `input_*` / `output_*` buckets (audio, reasoning) are added to input / output |
| `project` | `metadata.project`, else the Langfuse project's name |
| `feature` | `metadata.feature`, else the trace name, else the observation name |
| `team`, `customer_id` | `metadata.team`; `metadata.customer_id` |
| `user_id`, `trace_id` | `userId`; `traceId` |
| `environment` | `metadata.environment`, else Langfuse's environment (`default` becomes `production`) |
| `status`, `latency_ms` | `level = ERROR` is an error; `latency` × 1000 |
| `provider_reported_cost_usd` | `totalCost` (used only when Burnrate has no price for the model) |

## OpenRouter

`burnrate sync openrouter` reads `GET /api/v1/activity` once for the account and once per API key. It covers the last 30
finished UTC days, as totals per day, model and upstream endpoint.

| Burnrate | OpenRouter activity row |
|---|---|
| `request_id` | `openrouter:` + day + endpoint + start of the key's hash |
| `provider`, `model` | `openrouter`; the full slug, e.g. `anthropic/claude-opus-5.6` |
| `project` | the API key's name. Usage no listed key accounts for goes to `openrouter` |
| tokens | `input = prompt − cached`, `cached_input = cached`, `output = completion` (which includes reasoning) |
| `provider_reported_cost_usd` | `usage` (credits) + `byok_usage_inference` (what your own provider key was charged) |
| `attributes` | `requests` (calls in that row), `upstream_provider`, `own_key_cost_usd` |

## Local Claude Code and Codex logs

`burnrate local` reads these into a temporary database of its own. Conversation text is skipped.

| Burnrate | Claude Code (`~/.claude/projects`) | Codex (`~/.codex/sessions`) |
|---|---|---|
| one event | one reply, by message and request id, across all files | one `token_usage_record`; in older versions, one change of the running total |
| tokens | `message.usage`, 1:1, with one-hour cache writes | `input = input − cached − written` |
| `project` | the repository or folder the session ran in (its name only) | same |
| `feature` | `claude-code:main` or `claude-code:subagent` | `codex` |
| `trace_id` | the session | the session |

`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are followed if set. Codex logs it has compressed (`.jsonl.zst`) need Python 3.14
or later; otherwise they are skipped, and the command says how many.

## Cost formula

```
cost = input_tokens        × input_rate
     + cached_input_tokens × (cached_input_rate ?? input_rate)
     + (cache_write_tokens − cache_write_1h_tokens) × (cache_write_rate ?? input_rate)
     + cache_write_1h_tokens × one_hour_rate        (Anthropic: 2 × input_rate; others: as above)
     + output_tokens       × output_rate            (rates are USD / 1M tokens)
```

The price used is the latest registry entry for that model whose `effective_from` ≤ the event's day (events older than the first entry use the earliest one).
