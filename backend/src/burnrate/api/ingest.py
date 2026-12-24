from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from burnrate.config import get_settings
from burnrate.db import get_session
from burnrate.metrics import EVENTS_INGESTED
from burnrate.models import UsageEvent
from burnrate.otel import AGENT_OPERATION, logs_to_events, metrics_to_events, spans_to_events
from burnrate.schemas import EventBatchIn, EventIn, IngestError, IngestResult, ScoreBatchIn
from burnrate.security import require_ingest_key
from burnrate.services.ingest import ingest_events
from burnrate.services.traces import ingest_scores

router = APIRouter(prefix="/v1", tags=["ingest"], dependencies=[Depends(require_ingest_key)])


@router.post("/events", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def post_events(batch: EventBatchIn, session: Session = Depends(get_session)) -> IngestResult:
    if len(batch.events) > get_settings().max_batch_size:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"Batch exceeds {get_settings().max_batch_size} events; split it.",
        )
    return ingest_events(session, batch.events)


@router.post("/scores", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def post_scores(batch: ScoreBatchIn, session: Session = Depends(get_session)) -> IngestResult:
    """Quality scores for traces (eval results, thumbs up/down, labels), shown next to each trace's cost."""
    return ingest_scores(session, batch.scores)


@router.post("/otlp/v1/traces", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def post_otlp_traces(payload: dict, session: Session = Depends(get_session)) -> IngestResult:
    """OTLP/HTTP JSON receiver. Model-call spans with OpenTelemetry GenAI attributes become usage events."""

    def counted_traces(trace_ids: set[str]) -> set[str]:
        return set(session.scalars(
            select(UsageEvent.trace_id).distinct()
            .where(UsageEvent.trace_id.in_(trace_ids), UsageEvent.operation != AGENT_OPERATION)))

    return _ingest_otlp(session, *spans_to_events(payload, counted_traces))


@router.post("/otlp/v1/metrics", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def post_otlp_metrics(payload: dict, session: Session = Depends(get_session)) -> IngestResult:
    """OTLP/HTTP JSON metrics receiver for coding agents (Claude Code `claude_code.*` counters)."""
    return _ingest_otlp(session, *metrics_to_events(payload))


@router.post("/otlp/v1/logs", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def post_otlp_logs(payload: dict, session: Session = Depends(get_session)) -> IngestResult:
    """OTLP/HTTP JSON logs receiver for coding agents: OpenAI Codex and Gemini CLI response events."""
    return _ingest_otlp(session, *logs_to_events(payload))


def _ingest_otlp(session: Session, events: list[EventIn], errors: list[IngestError]) -> IngestResult:
    result = ingest_events(session, events) if events else IngestResult(accepted=0, duplicates=0, rejected=0)
    result.rejected = len(errors)
    result.errors = errors
    EVENTS_INGESTED.labels("rejected").inc(len(errors))
    return result
