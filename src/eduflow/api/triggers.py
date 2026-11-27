"""Authenticated FastAPI routes for assignment Trigger intake and status inspection."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError

from eduflow.approval.application import ErrorResponse
from eduflow.triggers.application import (
    AssignmentEventReceiptResponse,
    RiskEventReceiptResponse,
    TriggerApplication,
    TriggerEventStatusResponse,
    trigger_error_detail,
    trigger_status_for,
)
from eduflow.triggers.errors import TriggerError

_MAX_EVENT_BYTES = 300_000


class TriggerRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handler(request):
            try:
                return await handle(request)
            except (RequestValidationError, ValidationError):
                detail = trigger_error_detail(TriggerError("INVALID_EVENT"))
            except TriggerError as error:
                detail = trigger_error_detail(error)
            except Exception:
                detail = trigger_error_detail(TriggerError("PERSISTENCE_UNAVAILABLE"))
            return JSONResponse(
                status_code=trigger_status_for(detail.code),
                content=ErrorResponse(error=detail).model_dump(mode="json", exclude_none=True),
            )

        return safe_handler


router = APIRouter(route_class=TriggerRoute, tags=["triggers"])


def event_boundary(
    request: Request,
    event_token: Annotated[str | None, Header(alias="X-EduFlow-Event-Token")] = None,
) -> tuple[TriggerApplication, str]:
    if not event_token:
        raise TriggerError("FORBIDDEN")
    application = getattr(request.app.state, "trigger_application", None)
    if application is None:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    return application, event_token


BoundEvent = Annotated[tuple[TriggerApplication, str], Depends(event_boundary)]


@router.post("/triggers/assignment-submissions", status_code=202)
async def submit_assignment_event(
    request: Request,
    background_tasks: BackgroundTasks,
    bound: BoundEvent,
) -> AssignmentEventReceiptResponse:
    application, token = bound
    application.intake._authorize(token)
    raw_body = await request.body()
    if len(raw_body) > _MAX_EVENT_BYTES:
        raise TriggerError("INVALID_EVENT")
    receipt, reservation = await application.accept_assignment_event(raw_body, token=token)
    if reservation is not None:
        background_tasks.add_task(application.schedule_background_dispatch, reservation)
    return AssignmentEventReceiptResponse(receipt=receipt, dispatch_scheduled=reservation is not None)


@router.post("/triggers/academic-risk", status_code=202)
async def submit_risk_event(
    request: Request,
    background_tasks: BackgroundTasks,
    bound: BoundEvent,
) -> RiskEventReceiptResponse:
    application, token = bound
    application.intake._authorize(token)
    raw_body = await request.body()
    if len(raw_body) > _MAX_EVENT_BYTES:
        raise TriggerError("INVALID_EVENT")
    receipt, reservation, risk_case = await application.accept_risk_event(raw_body, token=token)
    if reservation is not None:
        background_tasks.add_task(application.schedule_background_dispatch, reservation)
    return RiskEventReceiptResponse(
        receipt=receipt, risk_case=risk_case, dispatch_scheduled=reservation is not None,
    )


@router.get("/triggers/events/{event_id}")
async def get_trigger_event_status(event_id: str, bound: BoundEvent) -> TriggerEventStatusResponse:
    application, token = bound
    return await application.get_event_status(event_id, token=token)
