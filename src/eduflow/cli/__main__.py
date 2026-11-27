"""Local approval and Trigger CLI. Run it with exclusive ownership of the configured stores."""
import argparse
import asyncio
from getpass import getpass
import os
from pathlib import Path
from secrets import compare_digest
import sys

from pydantic import ValidationError

from eduflow.approval.application import (
    DecisionBody, DecisionResponse, ErrorDetail, ErrorResponse, ReplacementBody,
    open_approval_application, reviewer_config, safe_error,
)
from eduflow.approval.errors import ApprovalServiceError
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.router.application import (
    OperatorConfig,
    open_interactive_application,
    operator_config,
    read_task_status_from_db,
)
from eduflow.router.errors import RouterError, router_error_detail
from eduflow.router.nl_schemas import InteractiveRequestResponse
from eduflow.triggers.application import (
    RiskTriggerSubmitResponse,
    TriggerDispatchSummary,
    TriggerSubmitResponse,
    event_source_config,
    open_trigger_application,
    trigger_error_detail,
)
from eduflow.triggers.errors import TriggerError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if len(sys.argv) > 1 and sys.argv[1] == "trigger":
            raise TriggerError("INVALID_EVENT")
        if len(sys.argv) > 1 and sys.argv[1] in ("request", "task"):
            raise RouterError("INVALID_INPUT")
        raise ApprovalServiceError("INVALID_INPUT")


def _arguments(argv):
    parser = _Parser(prog="python -m eduflow.cli")
    groups = parser.add_subparsers(dest="group", required=True)

    approval = groups.add_parser("approval", help="Review or execute an approved local action")
    commands = approval.add_subparsers(dest="command", required=True)
    for name in ("get", "decide", "replace", "recover", "execute"):
        command = commands.add_parser(name)
        command.add_argument("identity", metavar="ACTION_ID" if name == "execute" else "APPROVAL_ID")

    trigger = groups.add_parser("trigger", help="Ingest, inspect, or manually recover trigger events")
    trigger_commands = trigger.add_subparsers(dest="command", required=True)
    submit = trigger_commands.add_parser("submit", help="Ingest an assignment event from stdin")
    submit.add_argument("--no-dispatch", action="store_true", help="Record durable intake receipt without dispatching")

    submit_risk = trigger_commands.add_parser("submit-risk", help="Ingest a STUDENT_RISK event from stdin")
    submit_risk.add_argument("--no-dispatch", action="store_true", help="Record durable intake receipt without dispatching")

    status = trigger_commands.add_parser("status", help="Inspect canonical event and local dispatch status")
    status.add_argument("event_id", metavar="EVENT_ID")

    recover = trigger_commands.add_parser("recover", help="Manually recover and dispatch an unstarted reservation")
    recover_group = recover.add_mutually_exclusive_group(required=True)
    recover_group.add_argument("--event-id", dest="event_id")
    recover_group.add_argument("--dispatch-id", dest="dispatch_id")

    interactive = groups.add_parser("request", help="Submit natural-language interactive requests")
    request_commands = interactive.add_subparsers(dest="command", required=True)
    req_submit = request_commands.add_parser("submit", help="Submit an interactive TaskRequest from stdin")
    req_submit.add_argument("--no-wait", action="store_true", help="Return after task queueing without waiting")

    task = groups.add_parser("task", help="Inspect durable scheduler task status and audit trail")
    task_commands = task.add_subparsers(dest="command", required=True)
    task_status = task_commands.add_parser("status", help="Inspect task status, result, and audit events")
    task_status.add_argument("task_id", metavar="TASK_ID")

    try:
        return parser.parse_args(argv)
    except (TriggerError, RouterError):
        raise
    except ApprovalServiceError:
        if argv and argv[0] == "trigger":
            raise TriggerError("INVALID_EVENT") from None
        if argv and argv[0] in ("request", "task"):
            raise RouterError("INVALID_INPUT") from None
        raise


def _stdin_raw() -> str:
    body = sys.stdin.read(300_001)
    if len(body) > 300_000:
        raise ApprovalServiceError("INVALID_INPUT")
    return body


def _stdin_record(model):
    body = _stdin_raw()
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise ApprovalServiceError("INVALID_INPUT") from None


async def _run_approval(args):
    reviewer = reviewer_config()
    if reviewer is None:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
    token = os.environ.get("EDUFLOW_CLI_REVIEWER_TOKEN")
    if token is None and sys.stdin.isatty():
        token = getpass("Reviewer credential: ")
    if not token:
        raise ApprovalServiceError("FORBIDDEN")
    async with open_approval_application(
        business_path=os.environ.get("EDUFLOW_BUSINESS_DB"),
        checkpoint_path=os.environ.get("EDUFLOW_CHECKPOINT_DB"),
        reviewer=reviewer,
    ) as application:
        if args.command == "decide":
            return await application.decide(args.identity, _stdin_record(DecisionBody), token=token)
        if args.command == "replace":
            return await application.replace(args.identity, _stdin_record(ReplacementBody), token=token)
        operation = {"get": application.get, "recover": application.recover, "execute": application.execute}
        return await operation[args.command](args.identity, token=token)


async def _run_trigger(args):
    event_source = event_source_config()
    if event_source is None:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    reviewer = reviewer_config()
    if reviewer is not None and compare_digest(
        reviewer.token.encode("utf-8"), event_source.token.encode("utf-8"),
    ):
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    token = os.environ.get("EDUFLOW_CLI_EVENT_SOURCE_TOKEN")
    if token is None and sys.stdin.isatty():
        token = getpass("Event source credential: ")
    if not token:
        raise TriggerError("FORBIDDEN")
    async with open_trigger_application(
        business_path=os.environ.get("EDUFLOW_BUSINESS_DB"),
        checkpoint_path=os.environ.get("EDUFLOW_CHECKPOINT_DB"),
        event_source=event_source,
    ) as application:
        if args.command == "submit":
            application.intake._authorize(token)
            raw_body = sys.stdin.read(300_001)
            if len(raw_body) > 300_000:
                raise TriggerError("INVALID_EVENT")
            if args.no_dispatch:
                receipt, _ = await application.accept_assignment_event(raw_body, token=token)
                return TriggerSubmitResponse(
                    receipt=receipt, dispatch_scheduled=False, dispatch=None,
                )
            receipt, scheduled, summary = await application.submit_assignment_event(
                raw_body, token=token, wait=True,
            )
            return TriggerSubmitResponse(
                receipt=receipt, dispatch_scheduled=scheduled, dispatch=summary,
            )
        if args.command == "submit-risk":
            application.intake._authorize(token)
            raw_body = sys.stdin.read(300_001)
            if len(raw_body) > 300_000:
                raise TriggerError("INVALID_EVENT")
            if args.no_dispatch:
                receipt, _, risk_case = await application.accept_risk_event(raw_body, token=token)
                return RiskTriggerSubmitResponse(
                    receipt=receipt, risk_case=risk_case, dispatch_scheduled=False, dispatch=None,
                )
            receipt, risk_case, scheduled, summary = await application.submit_risk_event(
                raw_body, token=token, wait=True,
            )
            return RiskTriggerSubmitResponse(
                receipt=receipt, risk_case=risk_case, dispatch_scheduled=scheduled, dispatch=summary,
            )
        if args.command == "status":
            return await application.get_event_status(args.event_id, token=token)
        return await application.recover_unstarted(
            event_id=args.event_id, dispatch_id=args.dispatch_id, token=token,
        )


def _resolve_operator_and_token(*, allow_prompt: bool) -> tuple[OperatorConfig, str]:
    explicit = operator_config()
    reviewer = reviewer_config()
    event_source = event_source_config()
    if explicit is not None:
        operator = explicit
        token = os.environ.get("EDUFLOW_CLI_OPERATOR_TOKEN")
    elif reviewer is not None:
        operator = OperatorConfig(actor_id=reviewer.reviewer_id, token=reviewer.token)
        token = os.environ.get("EDUFLOW_CLI_OPERATOR_TOKEN")
        if token is None:
            token = os.environ.get("EDUFLOW_CLI_REVIEWER_TOKEN")
    else:
        raise RouterError("PERSISTENCE_UNAVAILABLE")

    if event_source is not None and compare_digest(operator.token.encode("utf-8"), event_source.token.encode("utf-8")):
        raise RouterError("PERSISTENCE_UNAVAILABLE")
    if token is None and allow_prompt and sys.stdin.isatty():
        token = getpass("Operator credential: ")
    if not token:
        raise RouterError("FORBIDDEN")
    return operator, token


def _configured_cli_retriever():
    index_path = os.environ.get("EDUFLOW_RETRIEVAL_INDEX")
    if not index_path:
        return None
    from functools import partial
    from eduflow.retrieval.bge import BgeSmallEnEmbedder
    from eduflow.retrieval.index import IndexSettings, retrieve_documents

    embedder = BgeSmallEnEmbedder()
    return partial(
        retrieve_documents,
        manifest_path=Path(os.environ.get("EDUFLOW_RETRIEVAL_MANIFEST", "data/synthetic/d5/manifest.json")),
        index_path=Path(index_path),
        embedder=embedder,
        settings=IndexSettings(max_tokens=embedder.max_tokens),
        min_similarity=-1.0,
    )


async def _run_request(args):
    operator, token = _resolve_operator_and_token(allow_prompt=False)
    reviewer = reviewer_config()
    business_path = os.environ.get("EDUFLOW_BUSINESS_DB")
    if not business_path:
        raise RouterError("PERSISTENCE_UNAVAILABLE")
    raw_body = sys.stdin.read(300_001)
    if len(raw_body) > 300_000:
        raise RouterError("INVALID_INPUT")
    async with open_interactive_application(
        business_path=business_path,
        checkpoint_path=os.environ.get("EDUFLOW_CHECKPOINT_DB"),
        operator=operator,
        reviewer=reviewer,
        retrieve=_configured_cli_retriever(),
    ) as application:
        return await application.submit_request(raw_body, token=token, wait=not args.no_wait)


async def _run_task(args):
    operator, token = _resolve_operator_and_token(allow_prompt=True)
    if not compare_digest(token.encode("utf-8"), operator.token.encode("utf-8")):
        raise RouterError("FORBIDDEN")
    business_path = os.environ.get("EDUFLOW_BUSINESS_DB")
    if not business_path:
        raise RouterError("PERSISTENCE_UNAVAILABLE")
    return read_task_status_from_db(Path(business_path), args.task_id)


async def _run(args):
    if args.group == "trigger":
        return await _run_trigger(args)
    if args.group == "request":
        return await _run_request(args)
    if args.group == "task":
        return await _run_task(args)
    return await _run_approval(args)


def main(argv=None) -> int:
    try:
        args = _arguments(argv)
        result = asyncio.run(_run(args))
    except ApprovalServiceError as error:
        print(ErrorResponse(error=safe_error(error)).model_dump_json(exclude_none=True))
        return 1
    except TriggerError as error:
        print(ErrorResponse(error=trigger_error_detail(error)).model_dump_json(exclude_none=True))
        return 1
    except RouterError as error:
        print(ErrorResponse(error=router_error_detail(error)).model_dump_json(exclude_none=True))
        return 1
    except SchedulerError as error:
        detail = ErrorDetail(code=error.code, message=str(error))
        print(ErrorResponse(error=detail).model_dump_json(exclude_none=True))
        return 1
    except Exception:
        print(ErrorResponse(error=safe_error(ApprovalServiceError("PERSISTENCE_UNAVAILABLE")))
              .model_dump_json(exclude_none=True))
        return 1
    print(result.model_dump_json())
    if isinstance(result, DecisionResponse) and result.continuation_error is not None:
        return 1
    if isinstance(result, (TriggerSubmitResponse, RiskTriggerSubmitResponse)) and result.dispatch is not None and result.dispatch.status == "FAILED":
        return 1
    if isinstance(result, TriggerDispatchSummary) and result.status == "FAILED":
        return 1
    if isinstance(result, InteractiveRequestResponse) and any(item.status in ("FAILED", "TIMED_OUT") for item in result.tasks):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
