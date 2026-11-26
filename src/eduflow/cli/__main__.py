"""Local approval CLI. Run it with exclusive ownership of the configured stores."""
import argparse
import asyncio
from getpass import getpass
import os
import sys

from pydantic import ValidationError

from eduflow.approval.application import (
    DecisionBody, DecisionResponse, ErrorResponse, ReplacementBody,
    open_approval_application, reviewer_config, safe_error,
)
from eduflow.approval.errors import ApprovalServiceError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ApprovalServiceError("INVALID_INPUT")


def _arguments(argv):
    parser = _Parser(prog="python -m eduflow.cli")
    groups = parser.add_subparsers(dest="group", required=True)
    approval = groups.add_parser("approval", help="Review or execute an approved local action")
    commands = approval.add_subparsers(dest="command", required=True)
    for name in ("get", "decide", "replace", "recover", "execute"):
        command = commands.add_parser(name)
        command.add_argument("identity", metavar="ACTION_ID" if name == "execute" else "APPROVAL_ID")
    return parser.parse_args(argv)


def _stdin_record(model):
    body = sys.stdin.read(300_001)
    if len(body) > 300_000:
        raise ApprovalServiceError("INVALID_INPUT")
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise ApprovalServiceError("INVALID_INPUT") from None


async def _run(args):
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


def main(argv=None) -> int:
    try:
        result = asyncio.run(_run(_arguments(argv)))
    except ApprovalServiceError as error:
        print(ErrorResponse(error=safe_error(error)).model_dump_json(exclude_none=True))
        return 1
    except Exception:
        print(ErrorResponse(error=safe_error(ApprovalServiceError("PERSISTENCE_UNAVAILABLE")))
              .model_dump_json(exclude_none=True))
        return 1
    print(result.model_dump_json())
    return int(isinstance(result, DecisionResponse) and result.continuation_error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
