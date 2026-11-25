"""Direct D7 smoke workflows using fictional data and the configured local model."""
import argparse
import asyncio
import json
import os
from pathlib import Path

from eduflow.storage.sqlite_store import get_worker_run
from eduflow.workers.grading import run_grading
from eduflow.workers.lesson_preparation import run_lesson
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest


async def main(args):
    fixture = json.loads(args.fixtures.read_text(encoding="utf-8"))
    report = {"model": os.environ.get("EDUFLOW_MODEL"), "database": str(args.database), "workflows": {}}
    for kind, request, operation in (
        ("grading", GradingRequest.model_validate(fixture["grading_request"]), run_grading),
        ("lesson", LessonRequest.model_validate(fixture["lesson_request"]), run_lesson),
    ):
        run_id = f"{args.run_prefix}-{kind}"
        try:
            extra = {"max_plan_steps": 2} if kind == "lesson" else {}
            outcome = await operation(request, db_path=args.database, run_id=run_id, **extra)
            status = {"outcome": outcome.model_dump(mode="json"), "error": None}
        except Exception as error:
            status = {"outcome": None, "error": type(error).__name__}
        ledger = get_worker_run(args.database, run_id)
        if ledger is not None:
            responses = [event["payload"] for event in ledger["events"] if event["kind"]=="MODEL_RESPONSE"]
            status.update(
                ledger_status=ledger["status"],
                termination_reason=ledger["termination_reason"],
                model_call_count=len([event for event in ledger["events"] if event["kind"]=="MODEL_CALL_STARTED"]),
                completed_model_calls=len(responses),
                plans=len(ledger["plans"]),
                event_kinds=[event["kind"] for event in ledger["events"]],
                usage=json.loads(ledger["usage_json"]) if ledger["usage_json"] else None,
            )
        report["workflows"][kind] = status
        args.output.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
        print(json.dumps({"worker":kind, "error":status["error"],
                          "ledger_status":status.get("ledger_status"),
                          "reason":status.get("termination_reason"),
                          "model_calls":status.get("model_call_count"),
                          "usage":status.get("usage")}),flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures",type=Path,default=Path("data/synthetic/d7/workflows.json"))
    parser.add_argument("--database",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--run-prefix",required=True)
    asyncio.run(main(parser.parse_args()))
