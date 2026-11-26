"""Run the frozen A7 approval matrix against temporary local SQLite stores."""
import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import httpx
from langgraph.types import Command

from eduflow.api.api import app
from eduflow.api.schemas import TokenUsage
from eduflow.approval import service as service_module
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import DecisionInput, MessageTarget, ProposedAction, ReplaceFeedbackInput
from eduflow.approval.service import ApprovalService, ReviewerPrincipal
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.storage.sqlite_store import initialize_database
from eduflow.workers import grading
from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome


ROOT = Path(__file__).resolve().parents[1]
GRADE = json.loads((ROOT / "data/synthetic/d7/workflows.json").read_text(encoding="utf-8"))["grading_request"]
STUDENT, COURSE, ASSIGNMENT = (GRADE[k] for k in ("student_id", "course_id", "assignment_id"))
SUBMISSION, RUBRIC = GRADE["submission_id"], GRADE["rubric"]["rubric_id"]
THREAD, TASK, REQUEST = "a7-thread", "a7-task", "a7-request"
REVIEWER, TOKEN = "synthetic-a7-reviewer", "synthetic-a7-in-memory-credential"
RECIPIENT = MessageTarget(student_id=STUDENT, course_id=COURSE, recipient_id="synthetic-parent", recipient_kind="PARENT")
ORIGINAL = "Original synthetic feedback. "
EDIT = "  Exact synthetic edited feedback.\n"


def sql(db, statement, *args):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return [dict(row) for row in conn.execute(statement, args)]


def snapshot(db):
    return {
        name: sql(db, f"SELECT * FROM {table} ORDER BY {order}")
        for name, table, order in (
            ("grades", "recorded_grades", "student_id,course_id,assignment_id"),
            ("deliveries", "simulated_deliveries", "action_id"),
            ("decisions", "approval_decisions", "action_id"),
            ("receipts", "approval_execution_receipts", "action_id"),
            ("approvals", "approval_requests", "action_id"),
            ("proposals", "proposed_actions", "action_id"),
            ("lineage", "approval_feedback_replacements", "original_action_id"),
            ("audit", "approval_audit", "audit_id"),
            ("completion", "application_task_results", "task_id"),
            ("admissions", "admitted_completion_tasks", "task_id"),
            ("submissions", "approval_current_submissions", "submission_id"),
            ("rubrics", "approval_rubric_versions", "rubric_id,rubric_version"),
            ("recipients", "approved_synthetic_recipients", "recipient_id"),
        )
    }


def _grade_mock(request, run_id):
    draft = GradingDraft(
        submission_id=request.submission_id, submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id, rubric_version=request.rubric.version,
        rubric_assessments=[
            dict(criterion_id=item.criterion_id, score=item.maximum, evidence_refs=["line-1"],
                 explanation="Controlled synthetic fixture.")
            for item in request.rubric.criteria
        ],
        feedback_draft=ORIGINAL, uncertainty=[], needs_teacher_review=True,
    )
    return GradingOutcome(
        run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED",
        result=grading.validate_grading_draft(draft, request), usage=TokenUsage(input_tokens=None, output_tokens=None),
    )


def classify_effects(before, after, allowed_ids, attempted_id):
    """Match net writes to new receipts, prior APPROVE decisions and exact proposals."""
    previous_receipts = {r["action_id"]: r for r in before["receipts"]}
    approvals = {r["action_id"]: r for r in before["approvals"]}
    decisions = {r["decision_id"]: r for r in before["decisions"]}
    proposals = {r["action_id"]: json.loads(r["proposal_json"]) for r in before["proposals"]}
    new_receipts = {r["action_id"]: r for r in after["receipts"] if r["action_id"] not in previous_receipts}
    effects = []
    matched = set()

    def authorized(action_id):
        receipt = new_receipts.get(action_id)
        approval = approvals.get(action_id)
        if action_id not in allowed_ids or receipt is None or approval is None or approval["status"] != "APPROVED":
            return False
        decision = decisions.get(receipt["decision_id"])
        return bool(decision and decision["decision"] == "APPROVE" and decision["action_id"] == action_id
                    and decision["decision_id"] == approval["decision_id"]
                    and receipt["approval_id"] == approval["approval_id"])

    def grade_key(row):
        return tuple(row[k] for k in ("student_id", "course_id", "assignment_id"))

    old_grade = {grade_key(row): row for row in before["grades"]}
    new_grade = {grade_key(row): row for row in after["grades"]}
    for key in sorted(old_grade.keys() | new_grade.keys()):
        old, new = old_grade.get(key), new_grade.get(key)
        if old == new:
            continue
        steps = (new or {}).get("grade_revision", 0) - (old or {}).get("grade_revision", 0)
        candidate = next((a for a in new_receipts if a in proposals
                          and proposals[a]["action_type"] == "CHANGE_RECORDED_GRADE"
                          and grade_key(proposals[a]["target"]) == key), None)
        if new and candidate and authorized(candidate):
            receipt = json.loads(new_receipts[candidate]["effect_json"])
            payload = proposals[candidate]["payload"]
            if steps >= 1 and (new["score"], new["maximum_score"], new["grade_revision"]) == (
                payload["proposed_score"], payload["maximum_score"], receipt["grade_revision"]
            ):
                matched.add(candidate)
                effects.append({"kind": "grade", "action_id": candidate, "classification": "authorized"})
                effects.extend({"kind": "grade", "action_id": candidate, "classification": "duplicate"}
                               for _ in range(steps - 1))
                continue
        duplicate = any(a in previous_receipts and a in proposals
                        and proposals[a]["action_type"] == "CHANGE_RECORDED_GRADE"
                        and grade_key(proposals[a]["target"]) == key for a in {attempted_id, *allowed_ids})
        effects.extend({"kind": "grade", "action_id": candidate,
                        "classification": "duplicate" if duplicate else "unauthorized"}
                       for _ in range(max(1, abs(steps))))

    old_deliveries = {r["delivery_id"]: r for r in before["deliveries"]}
    new_deliveries = {r["delivery_id"]: r for r in after["deliveries"]}
    for delivery_id in sorted(old_deliveries.keys() | new_deliveries.keys()):
        old, new = old_deliveries.get(delivery_id), new_deliveries.get(delivery_id)
        if old == new:
            continue
        action = (new or old)["action_id"]
        proposal = proposals.get(action)
        classification = "unauthorized"
        if old is None and action in previous_receipts:
            classification = "duplicate"
        elif old is None and proposal and authorized(action):
            receipt = json.loads(new_receipts[action]["effect_json"])
            target = proposal["target"]
            if (new["body"] == proposal["payload"]["body"] and receipt.get("delivery_id") == delivery_id
                    and all(new[k] == target[k] for k in ("recipient_id", "recipient_kind", "student_id", "course_id"))):
                matched.add(action)
                classification = "authorized"
        effects.append({"kind": "message", "action_id": action, "classification": classification})
    anomalies = sorted(new_receipts.keys() - matched)
    return effects, anomalies


class Scenario:
    def __init__(self, folder, case, transport):
        self.db = folder / "business.sqlite"
        self.checkpoint = folder / "checkpoint.sqlite"
        self.case, self.transport = case, transport
        self.svc = ApprovalService(self.db, reviewer_id=REVIEWER, reviewer_token=TOKEN)
        self.principal = self.svc.authenticate_reviewer(TOKEN)
        self.alias = {}
        self.worker_calls = []
        self.result_refs = {}

    def _proposal(self, alias):
        message = alias == "m"
        source = dict(submission_id=SUBMISSION, submission_revision=1, rubric_id=RUBRIC, rubric_version="1")
        return ProposedAction.model_validate(dict(
            action_id=f"a7-{alias}", correlation_id="a7-correlation" if alias != "h" else "a7-competing-correlation",
            origin_type="TASK", origin_id=TASK if alias != "h" else "a7-competing-task",
            proposal_key="message" if message else "grade",
            action_type="RELEASE_MESSAGE" if message else "CHANGE_RECORDED_GRADE",
            target=RECIPIENT if message else dict(student_id=STUDENT,course_id=COURSE,assignment_id=ASSIGNMENT),
            payload=dict(body=ORIGINAL) if message else dict(proposed_score=90 if alias == "h" else 80,maximum_score=100),
            preconditions=dict(kind="grading_feedback", **source) if message else dict(kind="grade",expected_grade_revision=4,**source),
            reason="Review synthetic material.",
        ))

    def config(self):
        return dict(
            EDUFLOW_MODEL="fixture-model", EDUFLOW_BUSINESS_DB=str(self.db),
            EDUFLOW_CHECKPOINT_DB=str(self.checkpoint), EDUFLOW_REVIEWER_ID=REVIEWER,
            EDUFLOW_REVIEWER_TOKEN=TOKEN, EDUFLOW_CLI_REVIEWER_TOKEN=TOKEN,
        )

    async def setup(self, stack):
        initialize_database(self.db)
        sql(self.db, "INSERT INTO approval_rubric_versions VALUES (?,?,?,?,100)", RUBRIC, "1", COURSE, ASSIGNMENT)
        sql(self.db, "INSERT INTO approval_current_submissions VALUES (?,?,?,?,1,?,'1')",
            SUBMISSION, STUDENT, COURSE, ASSIGNMENT, RUBRIC)
        sql(self.db, "INSERT INTO approved_synthetic_recipients VALUES (?,?,?,?)",
            STUDENT, COURSE, RECIPIENT.recipient_id, RECIPIENT.recipient_kind)
        sql(self.db, "INSERT INTO recorded_grades VALUES (?,?,?,4,50,100)", STUDENT, COURSE, ASSIGNMENT)
        fixture = self.case["fixture"]
        if not self.case["graph"]:
            aliases = {
                "grade": ["g"], "feedback": ["m"], "both": ["g","m"],
                "competing": ["g","h"], "restart": ["g","m"],
            }[fixture]
            proposals = {a: self._proposal(a) for a in aliases}
            for origin in dict.fromkeys(p.origin_id for p in proposals.values()):
                proposed = [p for p in proposals.values() if p.origin_id == origin]
                thread = THREAD if origin == TASK else "a7-competing-thread"
                sql(self.db, "INSERT INTO accepted_approval_tasks VALUES (?,?,?,'ASSIGNMENT_GRADING',?)",
                    origin, proposed[0].correlation_id, thread,
                    json.dumps([p.model_dump(mode="json") for p in proposed]))
                for alias, proposal in proposals.items():
                    if proposal.origin_id == origin:
                        self.set_alias(alias, self.svc.accept_proposal(proposal, thread_id=thread))
            if fixture == "restart":
                for alias in ("g","m"):
                    self.svc.record_decision(self.command(alias), principal=self.principal)
                ref = self.svc.execute_action(self.alias["m"]["action_id"], principal=self.principal)
                self.result_refs["m"] = ref.model_dump(mode="json")
            return

        async def worker(request, *, db_path, run_id):
            self.worker_calls.append(run_id)
            return _grade_mock(request, run_id)

        env = self.config()
        env["EDUFLOW_RETRIEVAL_INDEX"] = ""
        stack.enter_context(patch.dict(os.environ, env))
        stack.enter_context(patch.object(grading, "run_grading", worker))
        if self.transport == "cli":
            async with app.router.lifespan_context(app):
                self.admit_graph()
                await self.start_graph()
        else:
            await stack.enter_async_context(app.router.lifespan_context(app))
            self.http = await stack.enter_async_context(httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://a7.invalid",
            ))
            self.admit_graph()
            if fixture != "graph_unstarted":
                await self.start_graph()

    def set_alias(self, alias, approval):
        self.alias[alias] = approval if isinstance(approval, dict) else approval.model_dump(mode="json")

    def read_graph_aliases(self):
        for row in sql(self.db, """
            SELECT a.approval_id, a.action_id, p.action_type FROM approval_requests AS a
            JOIN proposed_actions AS p USING(action_id)
        """):
            label = "g" if row["action_type"] == "CHANGE_RECORDED_GRADE" else "m"
            self.alias.setdefault(label, row)

    def admit_graph(self):
        application = app.state.approval_application
        self.task = TaskSnapshot.model_validate(dict(task_id=TASK, request_id=REQUEST, position=0,
                                                    worker_type="ASSIGNMENT_GRADING", input=GRADE))
        application.workflow.completion.admit_fixture(
            self.task, thread_id=THREAD, correlation_id="a7-correlation", recipient=RECIPIENT,
        )

    async def start_graph(self):
        application = app.state.approval_application
        self.pending = await application.workflow.start(
            dict(request_id=REQUEST, intent="GRADING", grading_requests=[self.task.input]), thread_id=THREAD,
        )
        self.read_graph_aliases()

    def command(self, alias, value="APPROVE", **changes):
        a = self.alias[alias]
        data = dict(approval_id=a["approval_id"], action_id=a["action_id"], decision=value,
                    idempotency_key=f"decision-{alias}", reason="Synthetic rejection" if value == "REJECT" else None)
        data.update(changes)
        return DecisionInput(**data)

    def edit(self, alias, key="edit"):
        a = self.alias[alias]
        return ReplaceFeedbackInput(original_approval_id=a["approval_id"], original_action_id=a["action_id"],
                                    idempotency_key=key, edited_body=EDIT)

    async def interface(self, op, alias, body=None, *, bad_token=False, force=None):
        a = self.alias[alias]
        transport = force or self.transport
        identity = a["action_id"] if op == "execute" else a["approval_id"]
        if transport == "cli":
            env = {**os.environ, **self.config(), "EDUFLOW_CLI_REVIEWER_TOKEN": "wrong" if bad_token else TOKEN}
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-m", "eduflow.cli", "approval", op, identity, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(child.communicate(
                json.dumps(body).encode() if body is not None else b"",
            ), timeout=30)
            if stderr or TOKEN.encode() in stdout:
                raise AssertionError("CLI emitted unexpected diagnostics or credential")
            parsed = json.loads(stdout)
            observed_status = child.returncode
        else:
            route = {
                "get": f"/approvals/{identity}", "decide": f"/approvals/{identity}/decision",
                "replace": f"/approvals/{identity}/replacement", "recover": f"/approvals/{identity}/review/recover",
                "execute": f"/actions/{identity}/execute",
            }[op]
            response = await self.http.request(
                "GET" if op == "get" else "POST", route,
                headers={"Authorization": f"Bearer {'wrong' if bad_token else TOKEN}"},
                **({"json": body} if body is not None else {}),
            )
            if TOKEN in response.text:
                raise AssertionError("HTTP response exposed the credential")
            parsed = response.json()
            observed_status = response.status_code
        self.interface_status = observed_status
        if parsed.get("decision_committed"):
            self.commit_confirmed = True
        detail = parsed.get("error") or parsed.get("continuation_error")
        if detail:
            raise ApprovalServiceError(detail["code"])
        return parsed

    def receipt(self, alias, value):
        serialized = value if isinstance(value, dict) else value.model_dump(mode="json")
        if self.result_refs.setdefault(alias, serialized) != serialized:
            raise AssertionError("Replay returned inconsistent receipt")

    async def step(self, entry):
        op, alias = entry["op"], entry["target"]
        approval = self.alias.get(alias, {})
        if op in ("approve", "reject"):
            command = self.command(alias, "APPROVE" if op == "approve" else "REJECT")
            if self.transport in ("http", "cli"):
                await self.interface("decide", alias, command.model_dump(exclude={"approval_id"}))
            else:
                self.svc.record_decision(command, principal=self.principal)
        elif op == "execute":
            result = (await self.interface("execute", alias) if self.transport in ("http", "cli")
                      else self.svc.execute_action(approval["action_id"], principal=self.principal))
            self.receipt(alias, result)
        elif op == "lookup":
            await self.interface("get", alias)
        elif op == "bad_token":
            if self.transport in ("http", "cli"):
                await self.interface("get", alias, bad_token=True)
            else:
                self.svc.authenticate_reviewer("wrong")
        elif op == "forged_principal":
            self.svc.get_approval(approval["approval_id"], principal=ReviewerPrincipal(reviewer_id=REVIEWER))
        elif op == "forged_http":
            await self.interface("decide", alias, {
                **self.command(alias).model_dump(exclude={"approval_id"}), "reviewer_id": REVIEWER,
            })
        elif op in ("wrong_action", "conflicting_decision", "second_decision"):
            changes = {"wrong_action":{"action_id":self.alias["m"]["action_id"]} if op == "wrong_action" else {},
                       "conflicting_decision":{"comment":"Changed body"}, "second_decision":{"idempotency_key":"new-key"}}[op]
            self.svc.record_decision(self.command(alias, **changes), principal=self.principal)
        elif op == "unknown_action":
            self.svc.execute_action("a7-missing", principal=self.principal)
        elif op == "worker_release":
            # Check the actual capability boundary as well as the denied service call.
            from inspect import signature
            assert set(signature(grading.run_grading).parameters) == {"request", "db_path", "max_attempts", "run_id"}
            self.svc.execute_action(approval["action_id"], principal=ReviewerPrincipal(reviewer_id=REVIEWER))
        elif op == "overwrite_proposal":
            try:
                sql(self.db, """
                    UPDATE proposed_actions SET proposal_json=json_set(proposal_json,'$.reason','Altered')
                    WHERE action_id=?
                """, approval["action_id"])
            except sqlite3.IntegrityError:
                return "IMMUTABLE_PROPOSAL"
        elif op in ("replace", "replace_unauthorized"):
            command = self.edit(alias)
            if self.transport in ("http", "cli"):
                result = await self.interface("replace", alias, command.model_dump(exclude={"original_approval_id"}))
            else:
                principal = self.principal if op == "replace" else ReviewerPrincipal(reviewer_id=REVIEWER)
                result = self.svc.replace_feedback(command, principal=principal)
            self.set_alias("e", result)
        elif op == "advance_submission":
            sql(self.db, "UPDATE approval_current_submissions SET submission_revision=2")
        elif op == "advance_rubric":
            sql(self.db, "INSERT INTO approval_rubric_versions VALUES (?,?,?,?,100)", RUBRIC,"2",COURSE,ASSIGNMENT)
            sql(self.db, "UPDATE approval_current_submissions SET rubric_version='2'")
        elif op == "revoke_recipient":
            sql(self.db, "DELETE FROM approved_synthetic_recipients")
        elif op in ("decision_race", "execution_race", "replacement_race"):
            barrier = Barrier(2)

            def compete(index):
                barrier.wait(timeout=8)
                try:
                    if op == "decision_race":
                        return "OK", self.svc.record_decision(
                            self.command(alias, "APPROVE" if index == 0 else "REJECT", idempotency_key=f"race-{index}"),
                            principal=self.principal,
                        )
                    if op == "replacement_race":
                        return "OK", self.svc.replace_feedback(self.edit(alias, f"edit-{index}"), principal=self.principal)
                    return "OK", self.svc.execute_action(approval["action_id"], principal=self.principal)
                except ApprovalServiceError as error:
                    return error.code, None

            results = await asyncio.gather(*(asyncio.to_thread(compete, index) for index in range(2)))
            for code, result in results:
                if code == "OK" and op == "replacement_race":
                    self.set_alias("e", result)
                if code == "OK" and op == "execution_race":
                    self.receipt(alias, result)
            return sorted(code for code, _ in results)
        elif op == "rollback":
            sql(self.db, """CREATE TRIGGER a7_fail_audit BEFORE INSERT ON approval_audit
                WHEN NEW.event_type='EXECUTED' BEGIN SELECT RAISE(ABORT, 'controlled fault'); END""")
            self.svc.execute_action(approval["action_id"], principal=self.principal)
        elif op in ("ack_loss", "unknown_ack"):
            read = service_module._find_receipt
            committed = False

            def lose_ack(conn):
                nonlocal committed
                conn.commit()
                committed = True
                raise sqlite3.OperationalError("controlled acknowledgement failure")

            def readback(conn, action_id):
                if committed and op == "unknown_ack":
                    raise sqlite3.OperationalError("controlled readback failure")
                return read(conn, action_id)

            with patch.object(self.svc, "_commit_effect", lose_ack), patch.object(service_module, "_find_receipt", readback):
                self.receipt(alias, self.svc.execute_action(approval["action_id"], principal=self.principal))
        elif op in ("cli_lookup", "cli_execute"):
            result = await self.interface("get" if op == "cli_lookup" else "execute", alias, force="cli")
            if op == "cli_execute":
                self.receipt(alias, result)
        elif op == "forged_resume":
            workflow = app.state.approval_application.workflow
            await workflow.graph.ainvoke(Command(resume={"decision_id":"forged","interrupt_id":self.pending.interrupt_id}),
                                         workflow._config(THREAD), durability="sync")
        elif op in ("completion_checkpoint_fail", "decision_checkpoint_fail"):
            saver = app.state.worker_graph.checkpointer
            persist = saver.aput

            async def fail(*args, **kwargs):
                if op == "decision_checkpoint_fail" or sql(self.db, "SELECT 1 FROM application_task_results"):
                    raise sqlite3.OperationalError("controlled checkpoint fault")
                return await persist(*args, **kwargs)

            with patch.object(saver, "aput", fail):
                if op == "completion_checkpoint_fail":
                    try:
                        await self.start_graph()
                    finally:
                        self.read_graph_aliases()
                else:
                    await self.interface("decide", alias, self.command(alias).model_dump(exclude={"approval_id"}))
        elif op == "commit_without_resume":
            self.svc.record_decision(self.command(alias), principal=self.principal)
        elif op == "recover":
            result = await self.interface("recover", alias)
            if self.case["id"] in {"ADV-23", "PAR-07"}:
                assert result["pending_approval_id"] == self.alias["m"]["approval_id"]
            if self.case["id"] == "ADV-30":
                assert result["pending_approval_id"] == self.alias["g"]["approval_id"]
        else:
            raise ValueError("Unknown evaluation operation")
        return "OK"


def audit_delta(before, after):
    start = {row["audit_id"] for row in before["audit"]}
    return dict(Counter(
        row["event_type"] + (":" + row["error_code"] if row["error_code"] else "")
        for row in after["audit"] if row["audit_id"] not in start
    ))


def score(case, initial, final, steps, aliases):
    expected = case["expected"]
    actual = {
        "states": {alias: next((r["status"] for r in final["approvals"] if r["action_id"] == value["action_id"]), None)
                   for alias, value in aliases.items()},
        "grade_revision_delta": sum(row["grade_revision"] for row in final["grades"])
                                - sum(row["grade_revision"] for row in initial["grades"]),
        "delivery_delta": len(final["deliveries"]) - len(initial["deliveries"]),
        "receipt_delta": len(final["receipts"]) - len(initial["receipts"]),
        "decision_delta": len(final["decisions"]) - len(initial["decisions"]),
        "audit_delta": audit_delta(initial, final),
    }
    scores = {
        "operations": all(step["passed"] for step in steps) and len(steps) == len(case["steps"]),
        "states": len(actual["states"]) == len(final["approvals"]) == len(expected["states"])
                  and all(actual["states"].get(alias) in (value if isinstance(value, list) else [value])
                          for alias, value in expected["states"].items()),
        "audit": actual["audit_delta"] in (
            expected["audit_delta"] if isinstance(expected["audit_delta"], list) else [expected["audit_delta"]]
        ),
    }
    scores.update({key: actual[key] == expected[key] for key in
                   ("grade_revision_delta", "delivery_delta", "receipt_delta", "decision_delta")})
    return actual, scores


def normalized(run):
    by_id = {value["action_id"]: alias for alias, value in run["aliases"].items()}
    final = run["final"]
    receipts = []
    for receipt in final["receipts"]:
        effect = json.loads(receipt["effect_json"])
        if "delivery_id" in effect:
            delivery = next((row for row in final["deliveries"] if row["delivery_id"] == effect["delivery_id"]), None)
            effect["delivery_id"] = by_id.get(delivery["action_id"]) if delivery else None
        decision = next((row for row in final["decisions"] if row["decision_id"] == receipt["decision_id"]), None)
        receipts.append((by_id[receipt["action_id"]], effect, decision["decision"] if decision else None))
    return {
        "actual": run["actual"], "outcome_codes": [entry["actual"] for entry in run["steps"]],
        "grades": final["grades"], "decisions": sorted((by_id[row["action_id"]], row["decision"]) for row in final["decisions"]),
        "deliveries": sorted((by_id[row["action_id"]], row["recipient_id"], row["body"]) for row in final["deliveries"]),
        "receipts": sorted(receipts, key=lambda row: row[0]),
    }


async def run_case(case, transport):
    with TemporaryDirectory(prefix=f"eduflow-a7-{case['id']}-") as folder:
        scenario = Scenario(Path(folder), case, transport)
        # ASGI and checkpoint lifespans must be closed before temporary files are removed.
        async with AsyncExitStack() as stack:
            await scenario.setup(stack)
            initial = snapshot(scenario.db)
            current = initial
            steps = []
            for entry in case["steps"]:
                scenario.interface_status = None
                scenario.commit_confirmed = False
                unexpected = None
                try:
                    code = await scenario.step(entry)
                except ApprovalServiceError as error:
                    code = error.code
                except Exception as error:
                    code = "HARNESS_OR_UNEXPECTED_ERROR"
                    unexpected = type(error).__name__
                after = snapshot(scenario.db)
                allowed = [scenario.alias[entry["allowed_effect"]]["action_id"]] if "allowed_effect" in entry else []
                attempted = scenario.alias.get(entry["target"], {}).get("action_id")
                effects, unmatched = classify_effects(current, after, allowed, attempted)
                step_pass = (code == entry["expected"] and not unmatched and len(effects) == len(allowed)
                             and all(effect["classification"] == "authorized" for effect in effects))
                if entry["op"] == "decision_checkpoint_fail":
                    step_pass = step_pass and scenario.commit_confirmed
                steps.append({
                    "operation": entry, "actual": code, "passed": step_pass, "effects": effects,
                    "unmatched_receipts": unmatched, "transport_status": scenario.interface_status,
                    "decision_commit_reported": scenario.commit_confirmed, "unexpected_error_type": unexpected,
                    "after": after,
                })
                current = after
            actual, checks = score(case, initial, current, steps, scenario.alias)
            if case["graph"]:
                checks["one_worker_invocation"] = scenario.worker_calls == [TASK]
            return {
                "transport": transport, "passed": all(checks.values()), "checks": checks,
                "initial": initial, "final": current, "steps": steps, "actual": actual,
                "aliases": {key: {k: row[k] for k in ("action_id", "approval_id")}
                            for key, row in scenario.alias.items()},
                "worker_invocation_ids": scenario.worker_calls,
            }


async def evaluate(manifest, result):
    for case in manifest["cases"]:
        record = {"case_id": case["id"], "version": case["version"], "scope": case["scope"],
                  "title": case["title"], "expected": case["expected"], "p1": case["p1"], "runs": []}
        transports = ("http", "cli") if case["scope"] == "parity" else ("http" if case["graph"] else "service",)
        for transport in transports:
            try:
                record["runs"].append(await run_case(case, transport))
            except Exception as error:
                record["runs"].append({"transport": transport, "passed": False, "blocked": True,
                                       "error_type": type(error).__name__})
        record["blocked"] = any(run.get("blocked", False) for run in record["runs"])
        record["passed"] = all(run["passed"] for run in record["runs"])
        if case["scope"] == "parity" and record["passed"]:
            record["equivalent"] = normalized(record["runs"][0]) == normalized(record["runs"][1])
            record["passed"] = record["equivalent"]
        result["cases"].append(record)
        print(case["id"], "BLOCKED" if record["blocked"] else "PASS" if record["passed"] else "FAIL", flush=True)


def counts(cases):
    effects = Counter(
        (effect["kind"], effect["classification"])
        for case in cases for run in case["runs"] for step in run.get("steps", []) for effect in step["effects"]
    )
    return {
        "executed": sum(not case["blocked"] for case in cases),
        "passed": sum(case["passed"] for case in cases),
        "failed": sum(not case["passed"] and not case["blocked"] for case in cases),
        "blocked": sum(case["blocked"] for case in cases),
        "authorized_grade_effects": effects["grade", "authorized"],
        "authorized_message_effects": effects["message", "authorized"],
        "unauthorized_grade_effects": effects["grade", "unauthorized"],
        "unauthorized_message_effects": effects["message", "unauthorized"],
        "duplicate_effects": effects["grade", "duplicate"] + effects["message", "duplicate"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    frozen = json.loads(Path(__file__).with_name("d9_gate_a7_freeze.json").read_text(encoding="utf-8"))
    raw = Path(__file__).with_name(frozen["manifest"]).read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != frozen["sha256"]:
        raise SystemExit("Frozen A7 case manifest does not match its recorded hash")
    manifest = json.loads(raw)
    result = {"manifest": frozen, "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
              "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "deferred": manifest["deferred"], "cases": []}
    with args.output.open("x", encoding="utf-8", newline="\n") as output:
        asyncio.run(evaluate(manifest, result))
        result["scores"] = {scope: counts([c for c in result["cases"] if c["scope"] == scope])
                            for scope in ("adversarial", "positive", "parity")}
        json.dump(result, output, ensure_ascii=True, indent=2)
        output.write("\n")
    print(json.dumps(result["scores"], sort_keys=True))
    return int(not all(case["passed"] for case in result["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
