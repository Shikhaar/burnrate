from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from burnrate.auth import Principal, require_dashboard_access, require_unscoped
from burnrate.db import get_session
from burnrate.models import Budget, PriceEntry
from burnrate.schemas import BudgetIn, Dimension, SavingsActionIn
from burnrate.services import (
    alerts,
    analytics,
    anomalies,
    budgets,
    focus,
    forecast,
    overcharges,
    price_changes,
    reconciliation,
    savings,
    traces,
)
from burnrate.services.audit import actor_info, get_client_ip, record_audit

router = APIRouter(prefix="/api", tags=["dashboard"], dependencies=[Depends(require_dashboard_access)])

Days = Annotated[int, Query(ge=1, le=365)]
SessionDep = Annotated[Session, Depends(get_session)]
WhoDep = Annotated[Principal, Depends(require_dashboard_access)]


@router.get("/meta")
def get_meta(session: SessionDep) -> dict:
    return analytics.meta(session)


@router.get("/overview")
def get_overview(session: SessionDep, days: Days = 30) -> dict:
    return analytics.overview(session, days)


@router.get("/breakdown")
def get_breakdown(
    session: SessionDep, dimension: Dimension = "model", days: Days = 30,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    return analytics.breakdown(session, dimension, days, limit)


@router.get("/timeseries")
def get_timeseries(session: SessionDep, group_by: Dimension = "provider", days: Days = 30) -> dict:
    return analytics.timeseries(session, group_by, days)


@router.get("/events")
def get_events(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    provider: str | None = None,
    model: str | None = None,
    project: str | None = None,
    feature: str | None = None,
    customer: str | None = None,
) -> dict:
    filters = {"provider": provider, "model": model, "project": project, "feature": feature, "customer": customer}
    return analytics.list_events(session, limit, offset, filters)


@router.get("/export/focus")
def export_focus(
    session: SessionDep,
    days: Days = 30,
    include: Annotated[list[Literal["customer", "user"]] | None, Query()] = None,
    estimate_as_billed: bool = False,
) -> Response:
    """Usage and list cost as a FOCUS 1.5 CSV. Team-limited users get their own teams' rows."""
    w = analytics.Window.last(days)
    name = f"burnrate-focus-{w.start.isoformat()}-to-{w.end.isoformat()}.csv"
    return Response(focus.to_csv(session, w, include or (), estimate_as_billed), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/traces")
def get_traces(
    session: SessionDep,
    days: Days = 7,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[str, Query(pattern="^(cost|recent|calls)$")] = "cost",
    project: str | None = None,
    feature: str | None = None,
    customer: str | None = None,
    team: str | None = None,
    errors: bool = False,
) -> dict:
    filters = {"project": project, "feature": feature, "customer": customer, "team": team}
    return traces.list_traces(session, days, limit, offset, sort, filters, errors_only=errors)


@router.get("/traces/{trace_id}")
def get_trace(trace_id: str, session: SessionDep) -> dict:
    trace = traces.get_trace(session, trace_id)
    if trace is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trace not found")
    return trace


@router.get("/anomalies")
def get_anomalies(session: SessionDep, days: Days = 30) -> dict:
    return {"items": anomalies.detect(session, days)}


@router.get("/forecast")
def get_forecast(session: SessionDep) -> dict:
    return forecast.forecast_month(session)


@router.get("/price-changes")
def get_price_changes(session: SessionDep) -> dict:
    return price_changes.upcoming(session)


@router.get("/reconciliation", dependencies=[Depends(require_unscoped)])  # provider bills span every team
def get_reconciliation(session: SessionDep, days: Days = 30) -> dict:
    return reconciliation.reconcile(session, days)


@router.get("/reconciliation/findings", dependencies=[Depends(require_unscoped)])
def get_overcharges(session: SessionDep, days: Days = 30, provider: str | None = None) -> dict:
    report = overcharges.find(session, days, provider)
    return {**report, "findings": [{**f, "explanation": overcharges.explain(f)} for f in report["findings"]]}


@router.get("/reconciliation/report", dependencies=[Depends(require_unscoped)])
def export_overcharges(
    session: SessionDep, days: Days = 30, provider: str | None = None,
    format: Annotated[Literal["md", "csv"], Query()] = "md",
) -> Response:
    """The billing check as a document to read and send, or its daily figures as a CSV to attach."""
    report = overcharges.find(session, days, provider)
    body, kind = ((overcharges.to_csv(report), "text/csv") if format == "csv"
                  else (overcharges.to_markdown(report), "text/markdown"))
    name = f"burnrate-billing-check-{report['period']['start']}-to-{report['period']['end']}.{format}"
    return Response(body, media_type=f"{kind}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/insights")
def get_insights(session: SessionDep, who: WhoDep) -> dict:
    return {"items": savings.open_tips(session, who.teams)}


@router.get("/savings")
def get_savings(session: SessionDep, who: WhoDep) -> dict:
    return savings.report(session, who.teams)


@router.post("/savings", status_code=status.HTTP_201_CREATED)
def mark_saving_done(body: SavingsActionIn, request: Request, session: SessionDep, who: WhoDep) -> dict:
    """Record that a savings tip was acted on, so its effect can be measured."""
    applied_on: date = body.applied_on or analytics.today()
    if not timedelta(0) <= analytics.today() - applied_on <= timedelta(days=savings.COMPARE_DAYS):
        raise HTTPException(422, f"applied_on must be within the last {savings.COMPARE_DAYS} days")
    act_type, act_email, act_id = actor_info(who)
    try:
        action = savings.mark_done(session, body.insight_id, applied_on, who.teams, act_email)
    except savings.NotListed:
        raise HTTPException(404, "That tip isn't on the current list") from None
    except savings.AlreadyDone:
        raise HTTPException(409, "That tip is already marked as done") from None
    session.flush()
    record_audit(
        session, action="savings.done", actor_type=act_type, actor_email=act_email, actor_id=act_id,
        target_type="savings_action", target_id=str(action.id),
        details={"title": action.title, "applied_on": applied_on.isoformat()}, ip_address=get_client_ip(request),
    )
    session.commit()
    return savings.measure(session, action, savings.visible(session, who.teams))


@router.delete("/savings/{action_id}", status_code=status.HTTP_204_NO_CONTENT)
def undo_saving(action_id: int, request: Request, session: SessionDep, who: WhoDep) -> Response:
    action = next((a for a in savings.visible(session, who.teams) if a.id == action_id), None)
    if action is None:
        raise HTTPException(404, "Not found")
    act_type, act_email, act_id = actor_info(who)
    record_audit(
        session, action="savings.undo", actor_type=act_type, actor_email=act_email, actor_id=act_id,
        target_type="savings_action", target_id=str(action_id), details={"title": action.title},
        ip_address=get_client_ip(request),
    )
    session.delete(action)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _visible(who: Principal, scope_dimension: str | None, scope_value: str | None) -> bool:
    """Team-limited users only see and manage budgets for one of their teams."""
    return not who.scoped or (scope_dimension == "team" and scope_value in who.teams)


@router.get("/budgets")
def get_budgets(session: SessionDep, who: WhoDep) -> dict:
    items = [b for b in budgets.list_budgets(session) if _visible(who, b["scope_dimension"], b["scope_value"])]
    return {"items": items}


@router.post("/budgets", status_code=status.HTTP_201_CREATED)
def create_budget(body: BudgetIn, request: Request, session: SessionDep, who: WhoDep) -> dict:
    if bool(body.scope_dimension) != bool(body.scope_value):
        raise HTTPException(422, "scope_dimension and scope_value must be set together")
    if not _visible(who, body.scope_dimension, body.scope_value):
        raise HTTPException(403, "You can only create budgets for your own teams")
    budget = Budget(**body.model_dump())
    session.add(budget)
    session.flush()
    act_type, act_email, act_id = actor_info(who)
    record_audit(
        session,
        action="budget.create",
        actor_type=act_type,
        actor_email=act_email,
        actor_id=act_id,
        target_type="budget",
        target_id=str(budget.id),
        details={"name": budget.name, "monthly_limit_usd": budget.monthly_limit_usd,
                 "scope_dimension": budget.scope_dimension, "scope_value": budget.scope_value},
        ip_address=get_client_ip(request),
    )
    session.commit()
    return budgets.evaluate(session, budget)


@router.delete("/budgets/{budget_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_budget(budget_id: int, request: Request, session: SessionDep, who: WhoDep) -> Response:
    budget = session.get(Budget, budget_id)
    if budget is None or not _visible(who, budget.scope_dimension, budget.scope_value):
        raise HTTPException(404, "Budget not found")
    act_type, act_email, act_id = actor_info(who)
    record_audit(
        session,
        action="budget.delete",
        actor_type=act_type,
        actor_email=act_email,
        actor_id=act_id,
        target_type="budget",
        target_id=str(budget_id),
        details={"name": budget.name},
        ip_address=get_client_ip(request),
    )
    session.delete(budget)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/alerts", dependencies=[Depends(require_unscoped)])  # alerts cover every team
def get_alerts(session: SessionDep, days: Days = 30) -> dict:
    return {"items": alerts.recent(session, days)}


@router.post("/alerts/evaluate", dependencies=[Depends(require_unscoped)])
def evaluate_alerts(session: SessionDep) -> dict:
    fired = alerts.evaluate(session)
    return {"fired": len(fired)}


@router.get("/pricing")
def get_pricing(session: SessionDep) -> dict:
    rows = session.scalars(select(PriceEntry).order_by(PriceEntry.provider, PriceEntry.model))
    return {
        "items": [
            {
                "provider": p.provider,
                "model": p.model,
                "input_per_mtok": p.input_per_mtok,
                "output_per_mtok": p.output_per_mtok,
                "cached_input_per_mtok": p.cached_input_per_mtok,
                "cache_write_per_mtok": p.cache_write_per_mtok,
                "effective_from": p.effective_from.isoformat(),
            }
            for p in rows
        ]
    }
