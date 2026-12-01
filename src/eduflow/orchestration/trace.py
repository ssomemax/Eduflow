"""Safe activity metadata scoped to one scheduled worker invocation."""

from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging


usage_logger = logging.getLogger("eduflow.usage")


@dataclass
class TaskTrace:
    task_id: str
    correlation_id: str
    request_id: str
    model_tag: str | None
    prompt_version: str | None = None
    schema_version: str | None = None
    tool_version: str | None = None
    model_calls: int = 0
    stop_reason: str | None = None

    def fields(self, stop_reason: str | None = None) -> dict[str, object]:
        return {
            "task_id": self.task_id, "correlation_id": self.correlation_id,
            "request_id": self.request_id, "model_tag": self.model_tag,
            "prompt_version": self.prompt_version, "schema_version": self.schema_version,
            "tool_version": self.tool_version, "stop_reason": stop_reason,
        }


TASK_TRACE: ContextVar[TaskTrace | None] = ContextVar("eduflow_task_trace", default=None)


def set_versions(prompt: str, schema: str, tool: str | None = None) -> None:
    trace = TASK_TRACE.get()
    if trace is not None:
        trace.prompt_version = prompt
        trace.schema_version = schema
        trace.tool_version = tool


def emit_usage(record: dict[str, object], event: str, *, stop_reason: str | None = None) -> None:
    trace = TASK_TRACE.get()
    if trace is not None:
        if event == "run_usage":
            trace.stop_reason = stop_reason
        record = {**record, **trace.fields(stop_reason), "event": event}
    usage_logger.info("%s", json.dumps(record))
