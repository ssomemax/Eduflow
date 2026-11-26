"""Authenticated HTTP translation for the shared approval application."""
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from eduflow.approval.application import (
    ApprovalApplication, DecisionBody, DecisionResponse, ErrorResponse, ReplacementBody,
    ReviewResponse, safe_error, status_for,
)
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import ApprovalRequest, ExecutionReceipt


class ApprovalRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handler(request):
            try:
                return await handle(request)
            except (RequestValidationError, ValidationError):
                detail = safe_error(ApprovalServiceError("INVALID_INPUT"))
            except ApprovalServiceError as error:
                detail = safe_error(error)
            except Exception:
                detail = safe_error(ApprovalServiceError("PERSISTENCE_UNAVAILABLE"))
            return JSONResponse(
                status_code=status_for(detail.code),
                content=ErrorResponse(error=detail).model_dump(mode="json", exclude_none=True),
            )

        return safe_handler


router = APIRouter(route_class=ApprovalRoute, tags=["approval"])
_bearer = HTTPBearer(auto_error=False)


def boundary(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> tuple[ApprovalApplication, str]:
    if credentials is None:
        raise ApprovalServiceError("FORBIDDEN")
    application = getattr(request.app.state, "approval_application", None)
    if application is None:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
    return application, credentials.credentials


Bound = Annotated[tuple[ApprovalApplication, str], Depends(boundary)]


async def require_empty_body(request: Request) -> None:
    async for chunk in request.stream():
        if chunk:
            raise ApprovalServiceError("INVALID_INPUT")


@router.get("/approvals/{approval_id}")
async def get_approval(approval_id: str, bound: Bound) -> ApprovalRequest:
    application, token = bound
    return await application.get(approval_id, token=token)


@router.post("/approvals/{approval_id}/decision", responses={503: {"model": DecisionResponse | ErrorResponse}})
async def decide(approval_id: str, body: DecisionBody, bound: Bound, response: Response) -> DecisionResponse:
    application, token = bound
    result = await application.decide(approval_id, body, token=token)
    if result.continuation_error is not None:
        response.status_code = 503
    return result


@router.post("/approvals/{approval_id}/replacement")
async def replace(approval_id: str, body: ReplacementBody, bound: Bound) -> ApprovalRequest:
    application, token = bound
    return await application.replace(approval_id, body, token=token)


@router.post("/approvals/{approval_id}/review/recover", dependencies=[Depends(require_empty_body)])
async def recover(approval_id: str, bound: Bound) -> ReviewResponse:
    application, token = bound
    return await application.recover(approval_id, token=token)


@router.post("/actions/{action_id}/execute", dependencies=[Depends(require_empty_body)])
async def execute(action_id: str, bound: Bound) -> ExecutionReceipt:
    application, token = bound
    return await application.execute(action_id, token=token)
