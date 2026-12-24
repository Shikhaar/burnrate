from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BURNRATE_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./burnrate.db"
    cors_origins: list[str] = ["http://localhost:3000"]
    # Bearer token protecting the dashboard API (/api/*, including budget/alert writes). Empty = open; local demo only.
    dashboard_token: str = ""
    # Dashboard login (see `burnrate create-user`). Sessions last this many days; set cookie_secure=false only
    # for plain-http local development. The dashboard and API must share a site (e.g. app.x.com + api.x.com).
    session_days: int = 14
    cookie_secure: bool = True
    max_batch_size: int = 1000
    # Logging: "text" for local dev, "json" for production log pipelines.
    log_format: str = "text"
    log_level: str = "INFO"
    # Token-bucket limits (requests/minute, also the burst size). 0 disables.
    ingest_rate_limit_per_minute: int = 1200  # per ingest API key (SDKs batch, so this is generous)
    api_rate_limit_per_minute: int = 600  # per client IP on the dashboard API
    # Share rate limits across API replicas, e.g. redis://redis:6379/0. Empty = per-process limits.
    redis_url: str = ""
    # Comma-separated list of trusted reverse proxy IPs (e.g. "127.0.0.1,10.0.0.1").
    # When set and the direct connection matches, X-Forwarded-For is trusted for client IP recording.
    trusted_proxies: str = ""

    # Slack-compatible incoming webhook for budget/anomaly alerts (POST {"text": ...}).
    alert_webhook_url: str = ""  # fallback; a webhook saved in the dashboard (Settings → Alerts) wins
    # Encrypts the Slack link and Jira token saved from Settings. Keep it out of the database and its backups.
    # Generate with `burnrate generate-secret-key`; rotate with "<new>,<old>".
    secret_key: str = ""
    # Set by `burnrate local`: the data is this person's own coding-tool usage, shown on this computer only.
    local_view: bool = False
    plan_price_usd: float | None = None  # what they said their plan costs a month, shown next to the API prices
    # The API checks budgets and anomalies on its own every N minutes and posts new alerts. 0 = off (use cron).
    alert_interval_minutes: int = 15

    # Provider admin keys used by `burnrate sync` (never the app's inference keys). Only read-only endpoints are
    # called, but the keys can manage the account: give them to the sync job only, not the API service.
    openai_admin_key: str = ""
    anthropic_admin_key: str = ""

    # Google bills through a Cloud Billing export to BigQuery: the table (project.dataset.table), the path to the
    # JSON key of a service account that can read it, and the dataset's location unless it is in US or EU.
    google_billing_table: str = ""
    google_billing_credentials: str = ""
    google_billing_location: str = ""
    google_billing_services: str = "Vertex AI, Gemini API"  # service names on the bill that sell Gemini calls

    # AI coding tools imported as usage events (see `burnrate sync cursor|copilot`).
    cursor_admin_key: str = ""
    # Token for an org owner or billing manager; reads the org's billing usage report.
    github_token: str = ""
    github_org: str = ""

    # OpenRouter: a management key, which reads the activity report and can't make model calls (`burnrate sync
    # openrouter`).
    openrouter_key: str = ""

    # LLM gateways / tracing tools your apps already log to (see `burnrate sync litellm|langfuse`).
    # LiteLLM: proxy URL and a key that can read spend logs (a proxy_admin_viewer user's key is read-only).
    litellm_url: str = ""
    litellm_api_key: str = ""
    # Langfuse: the project's API keys. The host defaults to Langfuse Cloud EU, like Langfuse's own SDKs; US is
    # https://us.cloud.langfuse.com, and self-hosted is your own URL (Langfuse v4+).
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # Link from a trace in Burnrate to where its prompts live, for traces sent over OpenTelemetry or the
    # SDK, e.g. "https://phoenix.internal/projects/default/traces/{trace_id}". Langfuse imports link
    # to Langfuse on their own.
    trace_url_template: str = ""
    # Which trace scores mean a run succeeded, for cost per successful task, e.g. "resolved, answer_relevance>=0.7".
    # Empty = every yes/no score must be yes.
    success_scores: str = ""
    # Alert on any agent run that is still going and has cost this much, whatever is normal for it. 0 = off.
    runaway_run_usd: float = 50.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
