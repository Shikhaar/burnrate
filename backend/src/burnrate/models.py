"""Database models.

Design rule: raw usage (`UsageEvent`) is immutable. Cost is derived data stored separately in
`EventCost`, tagged with the price entry used, so pricing corrections can be re-applied without
touching what was observed. Provider-billed amounts live in `BilledCost` for reconciliation.
"""

from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from burnrate.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    prefix: Mapped[str] = mapped_column(String(16), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Updated at most once per LAST_USED_RESOLUTION, so ingest doesn't write on every batch.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    """A dashboard user. Login is required on `/api/*` as soon as any user exists."""

    __tablename__ = "users"
    # There is exactly one super admin; the database refuses a second even if two requests race.
    __table_args__ = (
        Index("uq_users_one_superadmin", "role", unique=True,
              sqlite_where=text("role = 'superadmin'"), postgresql_where=text("role = 'superadmin'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)  # stored lower-cased
    name: Mapped[str | None] = mapped_column(String(100))
    # Empty until an invited user sets their password; an empty hash can never match.
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    # superadmin (exactly one): everything · admin: users below admin, keys, settings ·
    # member: data + budgets · viewer: read-only
    role: Mapped[str] = mapped_column(String(10), default="admin", server_default="admin")
    # None = every team. A list limits every page to usage events whose `team` is in it.
    teams: Mapped[list | None] = mapped_column(JSON(none_as_null=True))  # None = all teams, stored as SQL NULL
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserInvite(Base):
    """One-time link to set a password: sent to new users, and used for admin-issued password resets."""

    __tablename__ = "user_invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSession(Base):
    """A signed-in browser. Only the SHA-256 of the cookie value is stored."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class UsageEvent(Base):
    __tablename__ = "usage_events"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_usage_events_request_id"),
        Index("ix_usage_events_day_provider", "day", "provider"),
        Index("ix_usage_events_day_project", "day", "project"),
        Index("ix_usage_events_timestamp", "timestamp"),
        Index("ix_usage_events_trace_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str | None] = mapped_column(String(128))
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    day: Mapped[date] = mapped_column(Date)

    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(120), index=True)
    operation: Mapped[str] = mapped_column(String(30), default="chat")

    # Attribution dimensions
    project: Mapped[str] = mapped_column(String(100), default="default")
    feature: Mapped[str | None] = mapped_column(String(100))
    team: Mapped[str | None] = mapped_column(String(100))
    environment: Mapped[str] = mapped_column(String(30), default="production")
    customer_id: Mapped[str | None] = mapped_column(String(100))
    user_id: Mapped[str | None] = mapped_column(String(100))
    trace_id: Mapped[str | None] = mapped_column(String(64))

    # Normalized token counts (see docs/event-schema.md):
    #   input_tokens        uncached prompt tokens
    #   cached_input_tokens prompt tokens served from cache (cache reads)
    #   cache_write_tokens  prompt tokens written to cache
    #   cache_write_1h_tokens  the part of cache_write_tokens kept for an hour, which costs more
    #   output_tokens       completion tokens, INCLUDING reasoning tokens
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_1h_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0)

    latency_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="success")
    source: Mapped[str] = mapped_column(String(20), default="sdk")
    provider_reported_cost_usd: Mapped[float | None] = mapped_column(Float)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    cost: Mapped["EventCost | None"] = relationship(back_populates="event", uselist=False)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cached_input_tokens + self.cache_write_tokens + self.output_tokens


class TraceScore(Base):
    """A quality score for a trace (one agent run or request chain): from Langfuse, or sent by an app.

    Kept apart from usage events so a trace's cost can be read next to how good its answer was.
    """

    __tablename__ = "trace_scores"
    __table_args__ = (
        UniqueConstraint("external_id", name="uq_trace_scores_external_id"),
        Index("ix_trace_scores_trace_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Idempotency key: "langfuse:<score id>", or the id an app sent. Re-sent scores are skipped.
    external_id: Mapped[str | None] = mapped_column(String(160))
    trace_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    # NUMERIC and BOOLEAN (1/0) scores have a value; CATEGORICAL ones have a label.
    data_type: Mapped[str] = mapped_column(String(20), default="NUMERIC")
    value: Mapped[float | None] = mapped_column(Float)
    label: Mapped[str | None] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(20), default="api")
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PriceEntry(Base):
    __tablename__ = "price_entries"
    __table_args__ = (UniqueConstraint("provider", "model", "effective_from", name="uq_price_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(120))
    # USD per 1M tokens
    input_per_mtok: Mapped[float] = mapped_column(Float)
    output_per_mtok: Mapped[float] = mapped_column(Float, default=0.0)
    cached_input_per_mtok: Mapped[float | None] = mapped_column(Float)
    cache_write_per_mtok: Mapped[float | None] = mapped_column(Float)
    effective_from: Mapped[date] = mapped_column(Date)


class EventCost(Base):
    __tablename__ = "event_costs"
    __table_args__ = (Index("ix_event_costs_day", "day"),)

    event_id: Mapped[int] = mapped_column(ForeignKey("usage_events.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    price_entry_id: Mapped[int | None] = mapped_column(ForeignKey("price_entries.id"))
    input_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    cached_input_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    cache_write_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    output_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # "priced" | "provider_reported" | "unpriced"
    method: Mapped[str] = mapped_column(String(20), default="priced")
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    event: Mapped[UsageEvent] = relationship(back_populates="cost")


class BilledCost(Base):
    """What the provider actually charged, per provider/day (from billing APIs or CSV exports)."""

    __tablename__ = "billed_costs"
    __table_args__ = (UniqueConstraint("provider", "day", "line_item", name="uq_billed_cost"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(50))
    day: Mapped[date] = mapped_column(Date, index=True)
    line_item: Mapped[str] = mapped_column(String(200), default="total")
    amount_usd: Mapped[float] = mapped_column(Float)
    # What the charge is for, when the provider says. Token types: input | cached_input | cache_write | output;
    # empty for charges that aren't for tokens. api_key_id is the provider's id for the key, not the key.
    model: Mapped[str | None] = mapped_column(String(120))
    token_type: Mapped[str | None] = mapped_column(String(20))
    api_key_id: Mapped[str | None] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(30), default="api")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Budget(Base):
    __tablename__ = "budgets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    scope_dimension: Mapped[str | None] = mapped_column(String(30))
    scope_value: Mapped[str | None] = mapped_column(String(120))
    monthly_limit_usd: Mapped[float] = mapped_column(Float)
    alert_threshold: Mapped[float] = mapped_column(Float, default=0.8)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Alert(Base):
    """A fired alert. `dedupe_key` makes evaluation idempotent: each condition notifies once."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(30))  # budget | anomaly | runaway | price_rise
    severity: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    delivery_error: Mapped[str | None] = mapped_column(String(500))
    # Jira ticket created for this alert (independent of the webhook delivery above).
    jira_issue_key: Mapped[str | None] = mapped_column(String(50))
    jira_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    jira_error: Mapped[str | None] = mapped_column(String(500))


class SavingsAction(Base):
    """A savings tip someone acted on, so the cost before and after can be compared."""

    __tablename__ = "savings_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    insight_id: Mapped[str] = mapped_column(String(500), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(500))
    project: Mapped[str] = mapped_column(String(100))
    feature: Mapped[str | None] = mapped_column(String(100))
    # The teams whose usage the tip was worked out from. None = all of them.
    teams: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    estimated_monthly_savings_usd: Mapped[float] = mapped_column(Float)
    applied_on: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by: Mapped[str | None] = mapped_column(String(254))


class AppSetting(Base):
    """Settings changed from the dashboard (e.g. the Slack webhook). Environment variables are the fallback."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AuditLog(Base):
    """An immutable record of an administrative, configuration, or authentication action.

    Append-only within the application. Tamper-resistant at the application layer,
    though direct SQL access to the underlying database retains raw write access.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_timestamp", "timestamp"),
        Index("ix_audit_logs_action", "action"),
        Index("ix_audit_logs_actor_email", "actor_email"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor_type: Mapped[str] = mapped_column(String(20), default="user")  # "user" | "cli" | "system"
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_email: Mapped[str] = mapped_column(String(254))  # user email or "server command"
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(40))  # "user", "api_key", "settings", "budget", "auth"
    target_id: Mapped[str | None] = mapped_column(String(100))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    ip_address: Mapped[str | None] = mapped_column(String(45))  # IPv4/IPv6

