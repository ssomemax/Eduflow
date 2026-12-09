"""Serve the deterministic workspace with synthetic evidence over loopback."""

import argparse
import asyncio
from contextlib import ExitStack, closing
from functools import partial
from hmac import compare_digest
import json
from time import monotonic
import os
import re
from unicodedata import normalize
import sqlite3
from pathlib import Path
from shutil import copyfile
from threading import Lock
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
import httpx
import uvicorn

from p2_demo import (
    CORPUS, OLLAMA, REFUND, _DeterministicOfflineEmbedder, database_env, mock_model_message,
)
from p2_trigger_eval import _assign_ev
from eduflow.api import api
from eduflow.api.workspace import AssignmentExample, RequestExample, RiskExample, WorkspaceCatalog
from eduflow.approval.schemas import MessageTarget
from eduflow.retrieval.index import IndexSettings, build_index, retrieve_documents
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.risk_authority import SqliteEvidenceAuthority
from eduflow.triggers.sources import seed_assignment
from eduflow.triggers.risk_sources import (
    LessonContextTemplate, seed_assessment_grade, seed_attendance_record, seed_course_session, seed_risk_enrollment,
)
from eduflow.workers.evidence_gate import ManifestEvidenceAuthority
from eduflow.workers.specialist_schemas import GradingRequest

app = api.app
D8_DATA = CORPUS.parent.parent / "d8_1"
UNANSWERABLE = "Does Alderfen reimburse commuting by helicopter?"
AMBIGUOUS = "Can you do it?"
LESSON = {
    "operation": "PREPARE", "course_id": "ALG101", "audience": "Fictional algebra students",
    "learning_level": "beginner", "duration_minutes": 20, "context_version": "workspace-demo-v1",
    "objectives": ["Explain equivalent fractions and check one example"],
    "context": {"dev-note": "Scaling the numerator and denominator equally preserves the value."},
}

# Demo-only load probe: RAG questions carrying this marker hold their model call until the burst has
# settled, so real /requests visibly fill the 3 worker slots and the 32-slot queue however slowly the
# browser submits them. Each held call lasts at least BURST_HOLD_SECONDS so the drain stays visible.
BURST_MARKER = "burst probe"
BURST_HOLD_SECONDS = 1.0
BURST_SETTLE_SECONDS = 2.0
_burst_seen = {"last": 0.0}

DEMO_ROLES = {
    "EDUFLOW_OPERATOR_ID": "workspace-demo-operator",
    "EDUFLOW_OPERATOR_TOKEN": "demo-operator",
    "EDUFLOW_REVIEWER_ID": "workspace-demo-reviewer",
    "EDUFLOW_REVIEWER_TOKEN": "demo-reviewer",
    "EDUFLOW_EVENT_SOURCE_ID": "workspace-demo-event-source",
    "EDUFLOW_EVENT_SOURCE_TOKEN": "demo-event-source",
}


def load_examples(directory: Path) -> list[AssignmentExample]:
    bundle = json.loads((directory / "scenarios.json").read_text(encoding="utf-8"))
    examples = {case["id"]: case for case in bundle["cases"]}
    ordered = (examples["assignment-current"], examples["assignment-superseded"])
    return [AssignmentExample(label=case["label"], body=case["body"]) for case in ordered]


def revision_evidence(revision: int) -> dict[str, str]:
    """rev 1 has no reason, rev 2 scales only the numerator, rev 3+ scale both by their own factor."""
    if revision == 1:
        return {"line-1": "1/2 = 2/4", "line-2": "because they look similar."}
    if revision == 2:
        return {"line-1": "1/2 = 2/4", "line-2": "I multiplied the top number by 2."}
    return {"line-1": f"1/2 = {revision}/{2 * revision}",
            "line-2": f"I multiplied the numerator and denominator by {revision}."}


# The fixture grades by these anchors; each is an exact phrase of its criterion description.
DEMO_CRITERIA = [
    {"criterion_id": "C1", "maximum": 6,
     "description": "6 if the equivalent fraction is correct, otherwise 0."},
    {"criterion_id": "C2", "maximum": 4,
     "description": "4 if the common factor is applied to both numerator and denominator, "
                    "2 if it is applied to only one part, otherwise 0."},
]


def demo_assignment_request(revision: int) -> GradingRequest:
    return GradingRequest(
        student_id="demo-learner", course_id="ALG101", assignment_id="dev-fractions",
        submission_id="demo-submission", submission_revision=revision,
        submission_evidence=revision_evidence(revision),
        rubric={"rubric_id": "dev-rubric", "version": "v2", "course_id": "ALG101",
                "assignment_id": "dev-fractions", "criteria": DEMO_CRITERIA},
    )


def _fixture_judgments(evidence: dict[str, str]) -> list[dict]:
    """Deterministic per-criterion scores with deductions that sum to maximum minus score."""
    reason = evidence["line-2"]
    if "numerator and denominator" in reason:
        justification = (4, [])
    elif "multiplied" in reason:
        justification = (2, [("applied to only one part", 2)])
    else:
        justification = (0, [("otherwise 0", 4)])
    judgments = []
    for (criterion_id, ref), (score, deductions) in zip((("C1", "line-1"), ("C2", "line-2")),
                                                         ((6, []), justification)):
        judgments.append({
            "criterion_id": criterion_id, "score": score,
            "evidence": {"kind": "observed", "refs": [ref]},
            "deductions": [{"rubric_anchor": anchor, "points": points,
                            "evidence": {"kind": "observed", "refs": [ref]}} for anchor, points in deductions],
        })
    return judgments


def fixture_grading_reply(schema: str, data: dict) -> dict:
    """Offline Draft and Judge replies for the two-criterion demo rubric.

    The first Judge answer on a partial-credit draft halves one deduction, so the real deterministic check
    raises deduction_score_mismatch and the worker spends its single EVALUATION_ARITHMETIC_RETRY. The
    re-answer, sent with arithmetic_correction, carries the correct deductions and passes.
    """
    request = data["request"]
    judgments = _fixture_judgments(request["submission_evidence"])
    partial = next((item for item in judgments if item["deductions"]), None)
    if schema == "GradingDraft":
        explanations = {"C1": "The stated fraction is equivalent to 1/2.",
                        "C2": "Scored against how the common factor is applied in line-2."}
        return {
            "submission_id": request["submission_id"], "submission_revision": request["submission_revision"],
            "rubric_id": request["rubric"]["rubric_id"], "rubric_version": request["rubric"]["version"],
            "rubric_assessments": [{"criterion_id": item["criterion_id"], "score": item["score"],
                                    "evidence_refs": item["evidence"]["refs"],
                                    "explanation": explanations[item["criterion_id"]]} for item in judgments],
            "feedback_draft": ("Correct equivalence, and the common factor is applied to both parts."
                               if partial is None else
                               "The equivalence is correct; apply the common factor to both numerator and denominator."),
            "uncertainty": [], "needs_teacher_review": True,
        }
    if partial is not None and "arithmetic_correction" not in data:
        first = partial["deductions"][0]
        first["points"] = first["points"] / 2
    return {
        "passed": True, "issues": [], "evidence_refs": sorted(request["submission_evidence"]),
        "suggested_corrections": [], "reflection_summary": "Scores, evidence and feedback match the rubric.",
        "criterion_judgments": judgments,
    }


ATTENDANCE_LESSON = {
    "objectives": ["Confirm the three recorded absences with the family and agree a catch-up check-in"],
    "audience": "Course teacher and the learner's parent", "learning_level": "beginner", "duration_minutes": 15,
    "context_version": "workspace-demo-attendance-v1",
    "context": {"attendance-note": "Absences count only after the session record is finalized."},
}


def fixture_attendance_reply(schema: str, data: dict) -> dict:
    """Offline attendance-risk replies: verify the absences first, no subject lesson is implied."""
    if schema == "LessonPlan":
        return {"plan_id": "demo-attendance-plan", "revision": 1, "steps": [{
            "step_id": "S1", "description": "Verify the recorded absences and plan a catch-up check-in",
            "expected_output": "Attendance check with the family and one catch-up check-in", "dependencies": [],
        }]}
    return {
        "step_id": data["step"]["step_id"], "plan_revision": data["plan"]["revision"],
        "status": "succeeded", "issues": [], "evidence_refs": sorted(data["citation_catalog"]),
        "content": "Check each finalized absence with the family, confirm whether any should be excused, "
                   "and schedule one catch-up check-in for the missed sessions.",
        "intervention_message_draft": (
            "Our records show three consecutive unexcused absences. Please confirm whether any of them should be "
            "excused, and let us arrange a short catch-up check-in for the missed sessions."
        ),
    }


def seed_demo_revision(db: Path, revision: int) -> dict:
    """Import one trusted synthetic submission revision; the source system, not an event, owns it."""
    request = demo_assignment_request(revision)
    content_ref = f"ref-demo-submission-r{revision}"
    seed_assignment(db, request, content_ref=content_ref)
    return _assign_ev(request, event_id=f"demo-assignment-event-r{revision}", key=f"demo-assignment-key-r{revision}",
                      corr=f"demo-assignment-correlation-r{revision}", content_ref=content_ref)


def seed_revision_examples(db: Path) -> list[AssignmentExample]:
    """rev 1 then rev 2: delivering rev 1 afterwards is a real SUPERSEDED suppression."""
    older = seed_demo_revision(db, 1)
    current = seed_demo_revision(db, 2)
    return [AssignmentExample(label="Current submission (rev 2)", body=current),
            AssignmentExample(label="Superseded submission (rev 1)", body=older)]


class DemoResubmission:
    """Demo-only control: the source system stores the learner's next submission revision.

    Every call seeds one more revision. An approved proposal for an older revision then fails with STALE_TARGET,
    and the new revision becomes the dispatchable example, so the lock can be shown again in the same launch.
    """

    def __init__(self, db: Path, examples: list[AssignmentExample]):
        self.db = db
        self.examples = examples
        self.revision = 2
        self.lock = Lock()

    def __call__(self) -> dict:
        with self.lock:
            self.revision += 1
            latest = seed_demo_revision(self.db, self.revision)
            self.examples[:] = [AssignmentExample(label="Resubmission", body=latest),
                                AssignmentExample(label="Superseded submission", body=self.examples[0].body)]
            return {"submission_id": "demo-submission", "submission_revision": self.revision}


demo_router = APIRouter(include_in_schema=False)


def _demo_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}},
                        headers={"Cache-Control": "no-store"})


@demo_router.get("/")
def demo_root():
    return RedirectResponse("/workspace", status_code=307)


@demo_router.post("/workspace/demo/resubmit")
def demo_resubmit(request: Request):
    resubmit = getattr(request.app.state, "workspace_demo_resubmit", None)
    if resubmit is None:
        return _demo_error(404, "NOT_FOUND", "Resubmission is only seeded in the built-in demo.")
    token = request.headers.get("X-EduFlow-Event-Token", "")
    if not compare_digest(token.encode(), DEMO_ROLES["EDUFLOW_EVENT_SOURCE_TOKEN"].encode()):
        return _demo_error(403, "FORBIDDEN", "The event source credential is required.")
    return resubmit()


def load_catalog(directory: Path) -> WorkspaceCatalog:
    catalog = json.loads((directory / "catalog.json").read_text(encoding="utf-8"))
    return WorkspaceCatalog(
        courses={item["course_id"]: item["title"] for item in catalog["courses"]},
        learners={item["student_id"]: item["display_name"] for item in catalog["learners"]},
    )


def recipient(db: Path, student_id: str, course_id: str, recipient_kind: str) -> MessageTarget:
    target = MessageTarget(student_id=student_id, course_id=course_id,
                           recipient_id=f"demo-{recipient_kind.lower()}-{student_id}", recipient_kind=recipient_kind)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
                     (target.student_id, target.course_id, target.recipient_id, target.recipient_kind))
    return target


def risk_example(db: Path, kind: str, label: str) -> RiskExample:
    case = json.loads((D8_DATA / "authority.json").read_bytes())["risk_cases"][0]
    ctx = case["context"]
    records = case["source_records"]
    enrollment_id = f"workspace-risk-{kind}"
    student_id, course_id = f"demo-{kind}-learner", f"demo-{kind}-course"
    revision = ctx["enrollment_evidence_revision"]
    seed_risk_enrollment(
        db, enrollment_id=enrollment_id, student_id=student_id, course_id=course_id,
        evidence_revision=revision, cutoff_at=ctx["cutoff_at"], policy_version=ctx["policy_version"],
        lesson_context=LessonContextTemplate.model_validate(
            ATTENDANCE_LESSON if kind == "attendance"
            else {key: value for key, value in LESSON.items() if key not in ("operation", "course_id")}),
        recipient=recipient(db, student_id, course_id, "PARENT"),
    )
    for row in records["attendance"] if kind == "attendance" else ():
        seed_course_session(db, course_id=course_id, session_id=row["session_id"],
                            session_sequence=row["session_sequence"],
                            held_at=f"2026-11-0{row['session_sequence']}T09:00:00Z")
        seed_attendance_record(
            db, enrollment_id=enrollment_id, session_id=row["session_id"], record_id=row["record_id"],
            record_revision=row["record_revision"], status=row["status"], finalized=row["finalized"],
            evidence_revision=revision,
        )
    for row in records["grades"] if kind == "grade" else ():
        seed_assessment_grade(
            db, enrollment_id=enrollment_id, assessment_id=row["assessment_id"], record_id=row["record_id"],
            record_revision=row["record_revision"], earned=row["earned"], maximum=row["maximum"],
            committed=row["committed"], effective_time=row["effective_time"], evidence_revision=revision,
        )
    return RiskExample(label=label, body={
        "event_id": f"{enrollment_id}-event", "event_type": "STUDENT_RISK", "entity_id": enrollment_id,
        "entity_revision": revision, "event_time": "2026-11-24T01:00:00Z",
        "effective_time": "2026-11-24T00:00:00Z", "correlation_id": f"{enrollment_id}-correlation",
        "idempotency_key": f"{enrollment_id}-key",
        "payload": {"student_id": student_id, "course_id": course_id, "changed_evidence_refs": [ref for ref in ctx["evidence_refs"] if ref["kind"] == kind]},
    })



class DemoAttainmentAuthority(ManifestEvidenceAuthority):
    def resolve_risk(self, *, case_id):
        return None


def request_examples() -> list[RequestExample]:
    cases = json.loads((D8_DATA / "invocations.json").read_bytes())["cases"]
    attainment = next(case["request"] for case in cases if case["case_id"] == "supported")
    return [
        RequestExample(label="Refund policy question", text=REFUND),
        RequestExample(label="Unsupported question", text=UNANSWERABLE),
        RequestExample(label="Ambiguous request", text=AMBIGUOUS),
        RequestExample(label="Equivalent fractions lesson", text="Prepare a lesson on equivalent fractions.",
                       lesson_request=LESSON),
        RequestExample(label="Count attainment", text="Count attainment for the demo cohort.", lesson_request=attainment),
    ]


REFUND_SOURCE = "refund-policy@1/p001"
_REFUND_WORDS = set("""
    a about after am amount an and apply applies are at back be before begins calendar can class classes
    course deadline days day do does enrollment eligible first for from get give how i if in is it last
    later least leave many may me much my of on pay paid percentage percent policy possible proportion
    rate receive refund refunds refundable rule rules scheduled session session's sessions six start starts
    student the there time timing to tuition voluntary what when which who will window withdraw withdrawal
    would you your one two three four five seven eight nine ten fewer less more than student learners learner
    cancel cancellation drop student-initiated by within available conditions fee fees possible full qualify
    refunded qualify qualifies how soon must fee's explain tell please could any earliest latest rule
""".split()) - {"cancel", "cancellation", "drop"}
_ZH_REFUND_WORDS = re.compile(
    r"自主退课|自愿退课|自愿退学|学费|退款|退费|退学|退课|退选|返还|退还|能退|可以退|怎么退|"
    r"退|报的课|课程|第一节课|第一堂课|首次上课|开课|开班|上课|课前|开始|"
    r"百分之|百分比|比例|多少|什么时候|何时|最晚|截止|时间|期限|提前|前|之后|以后|后|"
    r"自然日|天|日|几|多久|如何|怎么|可以|能|是否|还能|还|可|"
    r"申请|什么|条件|适用|规定|政策|规则|标准|如果|请问|请|我|的|了|是|吗|呢|为|"
    r"至少|不到|不足|以内|超过|[一二三四五六七八九十零两0-9%\s？，。！?！,.!]"
)


def _question_text(text: str) -> str:
    return normalize("NFKC", text).casefold().strip()


def _refund_intent(text: str) -> bool:
    text = _question_text(text)
    if re.search(r"[\u3400-\u9fff]", text):
        refund = any(word in text for word in ("退款", "退费", "学费", "退还"))
        tuition_scope = any(word in text for word in ("学费", "退学", "退课", "退选", "开课", "上课"))
        return refund and tuition_scope and not _ZH_REFUND_WORDS.sub("", text)
    words = set(re.findall(r"[a-z0-9]+", text))
    scope = {"tuition", "withdraw", "withdrawal"} & words
    refund = {"refund", "refunds", "refundable", "refunded"} & words
    return bool(scope and refund and all(word in _REFUND_WORDS or word.isdecimal() for word in words))


def _clarification_intent(text: str) -> bool:
    text = _question_text(text).rstrip("?!。 ")
    return text in {"can you do it", "can you help me", "what should i do", "帮我看看", "能帮我吗", "帮我处理一下"}


_WRITE_WORDS = ("改分", "改成", "成绩", "分数", "通知", "家长", "发消息", "grade", "score", "notify", "parent", "message")


def _write_intent(text: str) -> bool:
    """Chat asks for a grade change or a message: the router has no Worker that writes, so it must say so."""
    text = _question_text(text)
    return any(word in text for word in _WRITE_WORDS)


def _write_refusal(text: str) -> dict:
    if re.search(r"[㐀-鿿]", text):
        reason ="对话不能改分或发消息"
        clarification = "改分和通知家长都要走审批：先在「事件」页投递对应的作业或学业风险事件生成提案，再由审核员批准后执行。"
    else:
        reason = "Chat cannot change grades or send messages"
        clarification = ("Grade changes and parent messages need reviewer approval. In Events, dispatch the matching "
                         "assignment or academic-risk event to create a proposal, then a reviewer approves and "
                         "executes it.")
    return {"disposition": "CLARIFICATION", "reason": reason, "clarification": clarification, "workers": []}


def _chinese(text: str) -> bool:
    return re.search(r"[㐀-鿿]", text) is not None


def _clarification(text: str) -> dict:
    """A preset ambiguous request: ask for the missing task instead of guessing one."""
    if _chinese(text):
        reason, clarification = "缺少任务与课程", "请说明要做什么、针对哪门课，例如：学费退款规则问答，或准备一节等价分数课。"
    else:
        reason, clarification = "Task and course are missing", (
            "Say what to do and for which course, for example a tuition refund question or an equivalent-fractions lesson.")
    return {"disposition": "CLARIFICATION", "reason": reason, "clarification": clarification, "workers": []}


def _offline_boundary(text: str) -> dict:
    """Free text that no preset covers: the offline replay says so instead of pretending to understand it."""
    if _chinese(text):
        reason, clarification = "离线回放", "离线回放仅覆盖内置示例与规则边界"
    else:
        reason, clarification = "Offline replay", "Offline replay only covers the built-in examples and rule boundaries."
    return {"disposition": "CLARIFICATION", "reason": reason, "clarification": clarification, "workers": []}


def _fixture_reply(schema: str | None, document: dict) -> dict | None:
    """Demo-specific replies; every other specialist call keeps the shared p2_demo fixture."""
    if schema in ("GradingDraft", "EvaluationResult"):
        if document["request"]["rubric"]["rubric_id"] == "dev-rubric":
            return fixture_grading_reply(schema, document)
    elif schema in ("LessonPlan", "StepResult", "_RiskStepResult"):
        risk = document["request"]["risk_context"]
        if risk is not None and "REPEATED_UNEXCUSED_ABSENCE" in risk["reason_codes"]:
            return fixture_attendance_reply(schema, document)
    return None


def _select_document(request):
    source = "NONE"
    if _refund_intent(request["question"]):
        source = next((hit["chunk_id"] for hit in request["retrieved_passages"]
                       if hit["chunk_id"] == REFUND_SOURCE and hit.get("approved_evidence") is True), source)
    return {"role": "assistant", "content": json.dumps({"source_id": source})}


async def offline_post(client, url, **kwargs):
    payload = kwargs["json"]
    if str(url) != f"{OLLAMA}/api/chat":
        raise httpx.RequestError("Unexpected upstream in the offline workspace")
    if payload.get("format", {}).get("title") == "RouterDecision":
        request = json.loads(payload["messages"][1]["content"])
        text = request["text"]
        if BURST_MARKER in text.casefold():
            _burst_seen["last"] = monotonic()
        if not request["has_explicit_lesson_request"] and not _clarification_intent(text) and (
            _refund_intent(text) or text.rstrip().endswith(("?", "？"))
        ):
            result = {"disposition": "DISPATCH", "reason": "Question",
                      "workers": [{"worker_type": "RAG_QA", "query": text}]}
            message = {"role": "assistant", "content": json.dumps(result)}
        elif not request["has_explicit_lesson_request"] and _write_intent(text):
            message = {"role": "assistant", "content": json.dumps(_write_refusal(text), ensure_ascii=False)}
        elif request["has_explicit_lesson_request"]:
            message = mock_model_message(payload)
        else:
            reply = _clarification(text) if _clarification_intent(text) else _offline_boundary(text)
            message = {"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)}
    else:
        content = payload["messages"][1]["content"]
        document = json.loads(content) if content.startswith("{") else {}
        if "retrieved_passages" in document and BURST_MARKER in str(document.get("question", "")).casefold():
            started = monotonic()
            while monotonic() < max(started + BURST_HOLD_SECONDS, _burst_seen["last"] + BURST_SETTLE_SECONDS):
                await asyncio.sleep(0.05)
        if "retrieved_passages" in document:
            message = _select_document(document)
        elif (fixture := _fixture_reply(payload.get("format", {}).get("title"), document)) is not None:
            message = {"role": "assistant", "content": json.dumps(fixture)}
        else:
            message = mock_model_message(payload)
    return httpx.Response(200, request=httpx.Request("POST", url), json={
        "message": message, "prompt_eval_count": 25, "eval_count": 12,
    })


def serve(directory: Path, data_dir: Path | None, port: int) -> None:
    db = directory / "demo.sqlite"
    resubmit = None
    if data_dir:
        copyfile(data_dir / "demo.sqlite", db)
        examples = load_examples(data_dir)
        catalog = load_catalog(data_dir)
        initialize_database(db)
    else:
        initialize_database(db)
        examples = seed_revision_examples(db)
        resubmit = DemoResubmission(db, examples)
        catalog = WorkspaceCatalog(courses={"ALG101": "Equivalent fractions"}, learners={"demo-learner": "Demo Learner"})
    risk_examples = [
        risk_example(db, "attendance", "Simulate three consecutive absences"),
        risk_example(db, "grade", "Simulate a 15-point grade drop"),
    ]
    embedder = _DeterministicOfflineEmbedder()
    settings = IndexSettings(max_tokens=embedder.max_tokens)
    index = directory / "retrieval.npz"
    build_index(manifest_path=CORPUS, index_path=index, embedder=embedder, settings=settings)
    authority = SqliteEvidenceAuthority(db, fallback=DemoAttainmentAuthority(D8_DATA / "authority.json"))
    retrieve = partial(retrieve_documents, manifest_path=CORPUS, index_path=index,
                       embedder=embedder, settings=settings, min_similarity=-1.0)

    def demo_retrieve(question):
        return retrieve(REFUND if _refund_intent(question) else question)

    state = {
        "workspace_demo_tokens": {
            "events": DEMO_ROLES["EDUFLOW_EVENT_SOURCE_TOKEN"], "work": DEMO_ROLES["EDUFLOW_OPERATOR_TOKEN"],
            "reviews": DEMO_ROLES["EDUFLOW_REVIEWER_TOKEN"],
        },
        "workspace_assignment_examples": examples,
        "workspace_risk_examples": risk_examples,
        "workspace_request_examples": request_examples(),
        "workspace_catalog": catalog,
        "workspace_demo_resubmit": resubmit,
        "document_retriever": demo_retrieve,
    }
    environment = {
        **database_env(db), **DEMO_ROLES, "EDUFLOW_MODEL_PROVIDER": "ollama",
        "EDUFLOW_MODEL": "offline-workspace-fixture", "EDUFLOW_OLLAMA_URL": OLLAMA, "EDUFLOW_RETRIEVAL_INDEX": "",
    }
    print(f"Open http://127.0.0.1:{port}/workspace", flush=True)
    print("Event source: demo-event-source · Operator: demo-operator · Reviewer: demo-reviewer", flush=True)
    with ExitStack() as stack:
        for name, value in state.items():
            stack.enter_context(patch.object(app.state, name, value, create=True))
        stack.enter_context(patch.dict(os.environ, environment))
        stack.enter_context(patch.object(httpx.AsyncClient, "post", offline_post))
        stack.enter_context(patch.object(api, "open_approval_application",
                                        partial(api.open_approval_application, evidence_authority=authority)))
        # Demo-only controls exist for this process only; the plain app never serves them.
        routes = list(app.router.routes)
        stack.callback(app.router.routes.__setitem__, slice(None), routes)
        app.include_router(demo_router)
        uvicorn.run(app, host="127.0.0.1", port=port)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="Optional extracted synthetic demo pack")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="eduflow-workspace-demo-") as directory:
        serve(Path(directory), args.data_dir, args.port)


if __name__ == "__main__":
    main()
