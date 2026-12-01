"""Authenticated FastAPI routes for natural-language interactive requests and task inspection."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from eduflow.approval.application import ErrorDetail, ErrorResponse
from eduflow.approval.errors import ApprovalServiceError
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.router.application import InteractiveApplication
from eduflow.router.errors import RouterError, router_error_detail, router_status_for
from eduflow.router.nl_schemas import InteractiveRequestResponse, TaskInspectionResponse

_MAX_REQUEST_BYTES = 300_000


class InteractiveRoute(APIRoute):
    """Wrap route errors into canonical, secret-free ErrorResponse payloads."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handler(request):
            try:
                return await handle(request)
            except (RequestValidationError, ValidationError):
                detail = router_error_detail(RouterError("INVALID_INPUT"))
            except RouterError as error:
                detail = router_error_detail(error)
            except SchedulerError as error:
                detail = ErrorDetail(code=error.code, message=str(error))
            except ApprovalServiceError as error:
                detail = ErrorDetail(code=error.code, message=str(error), correlation_id=error.correlation_id)
            except Exception:
                detail = router_error_detail(RouterError("PERSISTENCE_UNAVAILABLE"))
            return interactive_error_response(detail)

        return safe_handler


router = APIRouter(route_class=InteractiveRoute, tags=["interactive"])
_bearer = HTTPBearer(auto_error=False)
OperatorCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def interactive_error_response(detail: ErrorDetail, *, status_code: int | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code if status_code is not None else router_status_for(detail.code),
        content=ErrorResponse(error=detail).model_dump(mode="json", exclude_none=True),
    )


def request_boundary(
    request: Request,
    credentials: OperatorCredentials,
) -> tuple[InteractiveApplication, str]:
    """Validate Bearer token and resolve app-owned InteractiveApplication."""
    if credentials is None:
        raise RouterError("FORBIDDEN")
    application = getattr(request.app.state, "interactive_application", None)
    if application is None:
        raise RouterError("PERSISTENCE_UNAVAILABLE")
    return application, credentials.credentials


BoundOperator = Annotated[tuple[InteractiveApplication, str], Depends(request_boundary)]


@router.post("/requests", status_code=202, responses={200: {"model": InteractiveRequestResponse}})
async def submit_interactive_request(
    request: Request,
    response: Response,
    bound: BoundOperator,
    wait: bool = Query(default=False),
) -> InteractiveRequestResponse:
    """Validate, deduplicate, route via NL Router, and admit interactive tasks."""
    application, token = bound
    application.authorize(token)
    raw_body = await request.body()
    if len(raw_body) > _MAX_REQUEST_BYTES:
        raise RouterError("INVALID_INPUT")
    result = await application.submit_request(raw_body, token=token, wait=wait)
    if result.disposition == "CLARIFICATION" or wait:
        response.status_code = 200
    else:
        response.status_code = 202
    return result


@router.get("/tasks/{task_id}")
async def inspect_task(task_id: str, bound: BoundOperator) -> TaskInspectionResponse:
    """Inspect a task's current status, terminal result, linked approvals, and audit trail."""
    application, token = bound
    return await application.get_task_status(task_id, token=token)
