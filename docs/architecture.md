# Architecture

```
  Your apps ──► Burnrate SDK (batched, async) ──┐   (LangChain handler, AI SDK middleware)
  OTel spans, coding-agent telemetry ──► OTLP ──┼──► POST /v1/*  ──► usage_events (immutable)
  Cursor / Copilot / OpenRouter ──► usage sync ─┼──────────────────────► │
                                                │                 pricing engine (versioned registry)
                                                │                        ▼
  Provider admin APIs ──► billing connectors ───┴──► billed_costs    event_costs (derived)
                                                                         │
                     analytics · forecast · anomalies · budgets · insights · reconciliation
                                                                         │
                                                         /api/* ──► Next.js dashboard
```

## Key decisions

**Raw usage and cost are separate tables.** `usage_events` records what was observed;
`event_costs` records what we *think* it cost and which price entry produced the number. Prices
change, registries get corrected, and providers introduce new token classes. Repricing rewrites
only derived data (`burnrate pricing --since 2026-09-01`) and never loses the original observation.

**Prices are versioned, not edited.** A price change is a new `price_entries` row with an
`effective_from` date, so a September report stays reproducible after an October price cut.

**Estimated ≠ billed, and we show the gap.** Token-based estimates miss things such as
unlogged retries, tool and search fees, rounding, and billing-day boundaries. The billing
connectors pull what each provider actually charged into `billed_costs`. The reconciliation view
compares the two only over days the provider has billed, and flags drift above a tolerance (2%).
Where the bill names models and token types, it also shows which of them the gap comes from, and
lists charges that aren't for tokens (web search, grounding, storage) on their own, since no token
count could have predicted them. A synced day replaces everything stored for that day, so a renamed
or corrected charge is never counted twice, and days a provider hasn't finished billing wait.

**A gap isn't a claim until it has a shape.** The billing check only says a charge is worth claiming when
the bill is a steady multiple of list price for several days, which is what a wrong rate looks like. Failed calls
that seem to be charged are something to ask about, and uneven gaps are more likely missing logs, so it says
to check those first. Each finding lists what else could explain it.

**Coding tools are imported, then costed at what they charged.** Cursor and GitHub Copilot
aren't called through an SDK, so `burnrate sync cursor|copilot` pulls their usage from admin APIs into
`usage_events` (idempotent keys, so re-syncing is safe). Their models aren't priced per token in the
registry, so each event's cost is what the tool billed, and reconciliation skips them. OpenRouter works the same way.

**Local logs never mix with a real database.** `burnrate local` reads Claude Code's and Codex's own logs into a temporary
database, like the demo's. Those logs don't say whether a call was paid per token or covered by a subscription, so next to
real bills they would look like a gap. Since that view has no login, it answers only on this computer and only under
its own address, so a website can't read it through your browser.

**Two collection paths, no forced gateway.** Teams add the SDK (one line per call) or point an
existing OpenTelemetry pipeline at `/v1/otlp/v1/traces`. Nothing sits in the inference request
path, so a Burnrate outage can never take down the product. The SDK queues in memory, flushes on
a background thread with retry/backoff, and swallows its own errors.

**Bounded, observable API.** Ingestion is rate-limited per API key, so one runaway integration can't starve
the rest, and the dashboard API is limited per client IP. With Redis configured, limits are one atomic token
bucket per caller shared by every replica (a Lua script using Redis's clock). Prometheus metrics cover
traffic by route, ingest outcomes, 429s, alerts and webhook deliveries. Every request gets an `X-Request-ID` that appears on
every log line written while handling it, and logs can be emitted as JSON for any log pipeline.

**Idempotent ingestion.** `request_id` carries a unique constraint, and SDK retries or replayed OTel
batches are counted as duplicates, so they are never double-billed.

**Statistics that don't cry wolf.** Anomaly detection uses a robust z-score (median/MAD over a
trailing 14-day window). A day must be statistically unusual (z ≥ 3.5), materially larger
(+50%), *and* at least $5 above baseline. One earlier spike can't inflate the baseline and mask
the next one.

**Runaway runs are caught while they run.** Spike detection needs a finished day. Each alert check
also looks at agent runs with a call in the last 30 minutes and flags one that has cost, or called,
more than 3× what 95% of that workflow's runs stayed under, or that passes a fixed limit
(`BURNRATE_RUNAWAY_RUN_USD`). Burnrate isn't in the request path, so it warns; it can't stop the run.

**Success is measured, not assumed.** Cost per success uses only runs with a yes/no score (or a
threshold you set) and spreads the cost of failed runs over the successful ones. The same scores
check model-routing tips: with 30 scored runs on each model, a tip is marked as backed by your
scores if the smaller model's success rate is, at worst, 5 points lower (95% interval), and dropped
if it is clearly worse. Runs are compared as two groups, not task by task, so it is evidence rather
than proof: send both models similar work.

**A saving is measured, not claimed.** Total spend moves with traffic and prices, so a finished tip is
judged on cost per successful call, with both periods priced on the same day's price list. The 95% range
comes from how much that cost varies between days. Two changes to one workload in the same weeks can't be
told apart, so their savings aren't added up.

**Exports follow a standard.** The FOCUS 1.5 export gives each token class its own row and puts
Burnrate's figure in `ListCost`, because tokens × published price is what that column means.

**Forecasting that's explainable.** The model is a linear trend over 28 days multiplied by a
day-of-week seasonality factor, with a 90% band from residual variance. It's simple enough for a
finance reviewer to verify, and the API returns which method was used.

**Recommendations are ranked by dollars.** Each insight rule (frontier model on light traffic,
uncached long prompts, paid-for failures) estimates monthly savings from observed traffic.

**Audit trail with secret redaction.** Changes to users, roles, teams, ingest keys, budgets, and alert connections,
as well as authentication events (logins, failed logins, invites accepted) and CLI commands, are recorded in `audit_logs`.
The table is append-only: the application provides no APIs or mechanisms to edit or delete audit entries. Sensitive credentials
(tokens, passwords, webhook URLs) are redacted to `"changed"` prior to persistence. Direct database operators retain raw SQL access
to underlying rows, as with any database table.

## Storage

SQLAlchemy 2.0 with one schema for SQLite (local/demo) and PostgreSQL (production; CI runs both).
Hot query paths are indexed on `(day, provider)`, `(day, project)` and `timestamp`. A `day` column is
denormalized at ingest, so daily rollups never need date functions that differ between databases.
At very high volume, the next step is to mirror `usage_events ⨝ event_costs` into a columnar store
(ClickHouse) behind the same service functions.
