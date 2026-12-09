"""Deterministic routing for explicitly typed, scoped graph requests."""
from collections.abc import Callable

from langgraph.types import Send
from pydantic import ValidationError

from eduflow.orchestration.schemas import GraphRequest, RoutingDecision, TaskSnapshot


class RoutingProtocolError(ValueError):
    """A routing implementation returned an invalid decision."""


def classify_request(request: GraphRequest) -> RoutingDecision:
    scopes = [
        intent for intent, value in (
            ("QA", request.message), ("GRADING", request.grading_requests),
            ("LESSON_PREP", request.lesson_request),
        ) if value is not None
    ]
    if request.intent == "UNKNOWN" or len(scopes) != 1 or scopes[0] != request.intent:
        return RoutingDecision(
            intent="UNKNOWN",
            reason="Please select one supported task: Q&A, assignment grading, or lesson preparation.",
        )
    return RoutingDecision(intent=request.intent, reason="Selected the explicit validated task intent")


def route_request(state, router: Callable = classify_request):
    request = GraphRequest.model_validate(state["request"])
    try:
        decision = RoutingDecision.model_validate(router(request))
    except ValidationError as error:
        raise RoutingProtocolError("Router returned an invalid decision") from error
    if decision.intent != "UNKNOWN" and classify_request(request).intent == "UNKNOWN":
        raise RoutingProtocolError("Router must clarify ambiguous input scopes")
    if decision.intent != "UNKNOWN" and decision.intent != request.intent:
        raise RoutingProtocolError("Router decision does not match the scoped request")
    worker_types = {
        "QA": "RAG_QA", "GRADING": "ASSIGNMENT_GRADING",
        "LESSON_PREP": "LESSON_PREPARATION", "UNKNOWN": "UNKNOWN",
    }
    if decision.intent == "GRADING":
        inputs = request.grading_requests
    elif decision.intent == "QA":
        inputs = [request.message]
    elif decision.intent == "LESSON_PREP":
        inputs = [request.lesson_request]
    else:
        inputs = [None]
    tasks = [
        TaskSnapshot(
            request_id=request.request_id, task_id=f"{state['invocation_id']}:{index}",
            position=index, worker_type=worker_types[decision.intent], input=value,
        )
        for index, value in enumerate(inputs)
    ]
    return {"route": decision, "tasks": tasks}


def dispatch(state):
    intent = state["route"].intent
    if intent == "GRADING":
        return [Send("grading", {"task": task.model_copy(deep=True)}) for task in state["tasks"]]
    return {"QA": "qa", "LESSON_PREP": "lesson", "UNKNOWN": "fallback"}[intent]
