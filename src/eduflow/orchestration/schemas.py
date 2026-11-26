"""Runtime-validated D8 requests and invocation-local graph state."""
import operator
from typing import Annotated, Literal, TypedDict

from pydantic import Field, model_validator

from eduflow.api.schemas import ChatResponse
from eduflow.workers.specialist_schemas import (
    GradingOutcome, GradingRequest, LessonRequest, LessonResult, StrictRecord, Text,
)

Intent = Literal["QA", "GRADING", "LESSON_PREP", "UNKNOWN"]
WorkerType = Literal["RAG_QA", "ASSIGNMENT_GRADING", "LESSON_PREPARATION", "UNKNOWN"]


class GraphRequest(StrictRecord):
    request_id: Text
    intent: Intent
    message: Text | None = None
    grading_requests: list[GradingRequest] | None = Field(default=None, min_length=1, max_length=10)
    lesson_request: LessonRequest | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        required = {
            "QA": self.message,
            "GRADING": self.grading_requests,
            "LESSON_PREP": self.lesson_request,
            "UNKNOWN": True,
        }
        if required[self.intent] is None:
            raise ValueError("The selected intent requires its task input")
        identities = [
            (item.student_id, item.course_id, item.assignment_id,
             item.submission_id, item.submission_revision)
            for item in self.grading_requests or []
        ]
        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate submission identity in grading batch")
        return self


class RoutingDecision(StrictRecord):
    intent: Intent
    reason: Text


class TaskSnapshot(StrictRecord):
    request_id: Text
    task_id: Text
    position: int = Field(ge=0)
    worker_type: WorkerType
    input: str | GradingRequest | LessonRequest | None

    @model_validator(mode="after")
    def matching_worker_input(self):
        expected = {
            "RAG_QA": str, "ASSIGNMENT_GRADING": GradingRequest,
            "LESSON_PREPARATION": LessonRequest, "UNKNOWN": type(None),
        }
        if not isinstance(self.input, expected[self.worker_type]):
            raise ValueError("Task input does not match its selected Worker")
        return self


class SafeGraphError(StrictRecord):
    code: Text
    message: Text


class WorkerResult(StrictRecord):
    request_id: Text
    task_id: Text
    worker_type: WorkerType
    status: Literal["SUCCEEDED", "INCOMPLETE", "FAILED", "TIMED_OUT", "CLARIFICATION_REQUIRED"]
    assignment_id: Text | None = None
    submission_id: Text | None = None
    submission_revision: int | None = None
    output: ChatResponse | GradingOutcome | LessonResult | None = None
    error: SafeGraphError | None = None
    clarification: Text | None = None


class GraphResponse(StrictRecord):
    request_id: Text
    route: RoutingDecision
    status: Literal["COMPLETED", "PARTIAL", "FAILED", "CLARIFICATION_REQUIRED"]
    results: list[WorkerResult] = Field(min_length=1)


class GraphState(TypedDict, total=False):
    request_id: str
    invocation_id: str
    request: GraphRequest
    route: RoutingDecision
    tasks: list[TaskSnapshot]
    results: Annotated[list[WorkerResult], operator.add]
    ordered_results: list[WorkerResult]
    review_thread_id: str
    review_correlation_id: str
    review_subject: dict | None
    review_receipts: dict[str, str]
