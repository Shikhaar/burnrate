from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Token columns are 32-bit on Postgres; no single call comes close to this.
MAX_TOKENS = 2**31 - 1

Dimension = Literal["provider", "model", "project", "feature", "team", "environment", "customer", "user"]


class EventIn(BaseModel):
    """One LLM call, normalized. See docs/event-schema.md for per-provider mapping."""

    request_id: str | None = Field(None, max_length=128, description="Idempotency key; duplicates are skipped.")
    timestamp: datetime | None = None
    provider: str = Field(..., min_length=1, max_length=50)
    model: str = Field(..., min_length=1, max_length=120)
    operation: str = Field("chat", max_length=30)

    project: str = Field("default", max_length=100)
    feature: str | None = Field(None, max_length=100)
    team: str | None = Field(None, max_length=100)
    environment: str = Field("production", max_length=30)
    customer_id: str | None = Field(None, max_length=100)
    user_id: str | None = Field(None, max_length=100)
    trace_id: str | None = Field(None, max_length=64)

    input_tokens: int = Field(0, ge=0, le=MAX_TOKENS)
    cached_input_tokens: int = Field(0, ge=0, le=MAX_TOKENS)
    cache_write_tokens: int = Field(0, ge=0, le=MAX_TOKENS)
    cache_write_1h_tokens: int = Field(0, ge=0, le=MAX_TOKENS, description="The part of cache_write_tokens written "
                                                                           "to a one-hour cache.")
    output_tokens: int = Field(0, ge=0, le=MAX_TOKENS)
    reasoning_tokens: int = Field(0, ge=0, le=MAX_TOKENS)

    latency_ms: int | None = Field(None, ge=0)
    status: Literal["success", "error", "timeout", "cancelled"] = "success"
    provider_reported_cost_usd: float | None = Field(None, ge=0)
    attributes: dict = Field(default_factory=dict)

    @field_validator("provider", "model")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("request_id")
    @classmethod
    def _blank_id(cls, v: str | None) -> str | None:
        return v.strip() or None if v is not None else None

    @field_validator("timestamp")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        # Naive means UTC; aware is converted so SQLite (which drops offsets) stores true UTC.
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)


    @model_validator(mode="after")
    def _long_writes_are_part_of_writes(self):
        if self.cache_write_1h_tokens > self.cache_write_tokens:
            raise ValueError("cache_write_1h_tokens is part of cache_write_tokens, so it can't be larger")
        return self


class EventBatchIn(BaseModel):
    events: list[EventIn]


class IngestError(BaseModel):
    index: int
    error: str


class IngestResult(BaseModel):
    accepted: int
    duplicates: int
    rejected: int
    errors: list[IngestError] = []


class BudgetIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    scope_dimension: Dimension | None = None
    scope_value: str | None = Field(None, max_length=120)
    monthly_limit_usd: float = Field(..., gt=0)
    alert_threshold: float = Field(0.8, gt=0, le=1)


class SavingsActionIn(BaseModel):
    insight_id: str = Field(..., min_length=1, max_length=500)
    applied_on: date | None = Field(None, description="The day it went live (UTC). Default: today.")


class ScoreIn(BaseModel):
    """A quality score for a trace: an eval result, a user's thumbs up, a reviewer's label."""

    trace_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=100)
    value: float | bool | None = Field(None, description="Numbers and booleans (true = 1). Omit for a label.")
    label: str | None = Field(None, max_length=100, description="A category, e.g. 'resolved' or 'escalated'.")
    id: str | None = Field(None, max_length=128, description="Idempotency key; re-sent scores are skipped.")
    timestamp: datetime | None = None

    @model_validator(mode="after")
    def _value_or_label(self):
        if self.value is None and not self.label:
            raise ValueError("Send a value or a label.")
        return self


class ScoreBatchIn(BaseModel):
    scores: list[ScoreIn] = Field(..., max_length=1000)
