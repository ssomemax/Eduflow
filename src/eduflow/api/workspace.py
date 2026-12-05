"""Local browser workspace and role-scoped read endpoints."""

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from eduflow.approval.schemas import Identifier
from eduflow.triggers.schemas import TriggerEvent

from .approvals import ApprovalRoute, Bound
from .requests import BoundOperator, InteractiveRoute
from .triggers import BoundEvent, TriggerRoute
from .workspace_queries import (
    AssignmentEventSummary, ReviewDetail, ReviewInboxItem, RunDetail, RunSummary,
    read_assignment_events, read_review_detail, read_review_inbox, read_run_detail, read_runs,
)


_ASSETS = Path(__file__).with_name("workspace_assets")
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_PAGE_HEADERS = {
    **_HEADERS,
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'",
}
Limit = Annotated[int, Query(ge=1, le=100)]

router = APIRouter()
_work = APIRouter(route_class=InteractiveRoute)
_reviews = APIRouter(route_class=ApprovalRoute)
_events = APIRouter(route_class=TriggerRoute)


class AssignmentExample(BaseModel):
    label: str
    body: TriggerEvent


class WorkspaceCatalog(BaseModel):
    courses: dict[Identifier, Identifier]
    learners: dict[Identifier, Identifier]

    def names(self, course_id: str, student_id: str) -> dict[str, str | None]:
        return {"course_name": self.courses.get(course_id), "learner_name": self.learners.get(student_id)}


_EMPTY_CATALOG = WorkspaceCatalog(courses={}, learners={})


def _catalog(request: Request) -> WorkspaceCatalog:
    return getattr(request.app.state, "workspace_catalog", _EMPTY_CATALOG)


@router.get("/workspace", include_in_schema=False)
def workspace_page() -> FileResponse:
    return FileResponse(_ASSETS / "index.html", headers=_PAGE_HEADERS)


@router.get("/workspace/assets/{filename}", include_in_schema=False)
def workspace_asset(filename: Literal["workspace.css", "workspace.js", "views.js", "i18n.js"]) -> FileResponse:
    media_type = "text/css" if filename.endswith(".css") else "text/javascript"
    return FileResponse(_ASSETS / filename, media_type=media_type, headers=_HEADERS)


@_work.get("/runs")
def workspace_runs(bound: BoundOperator, limit: Limit = 50) -> list[RunSummary]:
    application, token = bound
    application.authorize(token)
    return read_runs(application.db_path, limit)


@_work.get("/runs/{task_id}")
def workspace_run(task_id: Identifier, bound: BoundOperator) -> RunDetail:
    application, token = bound
    application.authorize(token)
    return read_run_detail(application.db_path, task_id)


@_reviews.get("/reviews")
def workspace_inbox(request: Request, bound: Bound, limit: Limit = 50) -> list[ReviewInboxItem]:
    application, token = bound
    application.approvals.authenticate_reviewer(token)
    catalog = _catalog(request)
    return [item.model_copy(update=catalog.names(item.course_id, item.student_id))
            for item in read_review_inbox(application.approvals.db_path, limit)]


@_reviews.get("/reviews/{approval_id}")
def workspace_review(approval_id: Identifier, request: Request, bound: Bound) -> ReviewDetail:
    application, token = bound
    application.approvals.authenticate_reviewer(token)
    detail = read_review_detail(application.approvals.db_path, approval_id)
    target = detail.approval.proposal.target
    return detail.model_copy(update=_catalog(request).names(target.course_id, target.student_id))


@_events.get("/events")
def workspace_events(bound: BoundEvent, limit: Limit = 50) -> list[AssignmentEventSummary]:
    application, token = bound
    application.intake._authorize(token)
    return read_assignment_events(application.db_path, limit)


@_events.get("/examples")
def workspace_examples(request: Request, bound: BoundEvent) -> list[AssignmentExample]:
    application, token = bound
    application.intake._authorize(token)
    return getattr(request.app.state, "workspace_assignment_examples", [])


for view in (_work, _reviews, _events):
    router.include_router(view, prefix="/workspace/api", tags=["workspace"])

