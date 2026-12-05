"""Behavior checks for the browser workspace over the existing EduFlow services."""

from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from eduflow.api.api import app
from eduflow.api.workspace import WorkspaceCatalog
from eduflow.storage.sqlite_store import initialize_database
from tests.test_assignment_trigger_api import install_mock_worker, make_event_data, seed_submission
from tests.test_interactive_interfaces import OP_HEADERS, OP_TOKEN, REV_HEADERS, SRC_HEADERS, configure_env, sql


@pytest.fixture
def seeded_workspace(tmp_path, monkeypatch):
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=True)
    initialize_database(db)
    previous = make_event_data()
    current = make_event_data(
        event_id="workspace-current", idempotency_key="workspace-current", submission_revision=2,
        content_ref="workspace-content-r2",
    )
    seed_submission(db, previous, with_recipient=False, evidence_text="Preliminary answer.")
    seed_submission(db, current, with_recipient=False, evidence_text="The corrected answer shows its work.")
    install_mock_worker(monkeypatch)
    catalog = WorkspaceCatalog(courses={"course-b4-1": "Practical Fractions"},
                               learners={"student-b4-1": "Demo Learner"})
    monkeypatch.setattr(app.state, "workspace_catalog", catalog, raising=False)
    return db, previous, current


def wait_for_run(client, task_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/workspace/api/runs/{task_id}", headers=OP_HEADERS)
        assert response.status_code == 200, response.text
        result = response.json()
        if result["task"]["status"] == "SUCCEEDED" and result["reviews"]:
            return result
        assert result["task"]["status"] in {"QUEUED", "RUNNING", "SUCCEEDED"}, result
        sleep(0.02)
    pytest.fail("Grading run did not produce a review")


def test_workspace_assignment_trace_survives_reopening(seeded_workspace):
    db, previous, current = seeded_workspace
    with TestClient(app) as client:
        assert client.get("/workspace").status_code == 200
        assert client.get("/workspace/api/runs", headers=OP_HEADERS).json() == []
        assert client.get("/workspace/api/reviews", headers=REV_HEADERS).json() == []
        assert client.get("/workspace/api/events", headers=SRC_HEADERS).json() == []

        old = client.post("/triggers/assignment-submissions", json=previous, headers=SRC_HEADERS)
        assert old.status_code == 202
        assert old.json()["receipt"]["disposition"] == "SUPERSEDED"
        assert old.json()["receipt"]["task_id"] is None

        intake = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS)
        assert intake.status_code == 202
        assert intake.json()["dispatch_scheduled"] is True
        task_id = intake.json()["receipt"]["task_id"]
        run = wait_for_run(client, task_id)
        approval_id = run["reviews"][0]["approval_id"]
        review_path = f"/workspace/api/reviews/{approval_id}"

        events = client.get("/workspace/api/events", headers=SRC_HEADERS).json()
        assert {row["event_id"]: row["disposition"] for row in events} == {
            previous["event_id"]: "SUPERSEDED", current["event_id"]: "RESERVED",
        }
        assert [row["task_id"] for row in client.get("/workspace/api/runs", headers=OP_HEADERS).json()] == [task_id]
        inbox = client.get("/workspace/api/reviews", headers=REV_HEADERS).json()
        assert [row["approval_id"] for row in inbox] == [approval_id]
        assert inbox[0]["learner_name"] == "Demo Learner"
        view = client.get(review_path, headers=REV_HEADERS).json()
        assert view["course_name"] == "Practical Fractions"
        approval = view["approval"]
        assert approval["status"] == "PENDING_APPROVAL"
        assert view["grading_input"]["submission_revision"] == 2
        assert view["grading_input"]["submission_evidence"] == {"line-1": "The corrected answer shows its work."}
        assert view["grading_result"]["proposed_score"] == 8
        assert view["decision"] is None and view["receipt"] is None

        replay = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS)
        assert replay.status_code == 202
        assert replay.json()["dispatch_scheduled"] is False
        assert replay.json()["receipt"]["task_id"] == task_id

        execute = f'/actions/{approval["action_id"]}/execute'
        assert client.post(execute, headers=REV_HEADERS).json()["error"]["code"] == "APPROVAL_REQUIRED"
        decided = client.post(
            f"/approvals/{approval_id}/decision", headers=REV_HEADERS,
            json={"action_id": approval["action_id"], "idempotency_key": "workspace-approve", "decision": "APPROVE"},
        )
        assert decided.status_code == 200
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)]
        approved = client.get(review_path, headers=REV_HEADERS).json()
        assert approved["approval"]["status"] == "APPROVED"
        assert approved["decision"]["decision"] == "APPROVE"
        assert approved["receipt"] is None

        applied = client.post(execute, headers=REV_HEADERS)
        assert applied.status_code == 200
        assert client.post(execute, headers=REV_HEADERS).json() == applied.json()
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(1,)]

    with TestClient(app) as reopened:
        assert reopened.get(review_path, headers=REV_HEADERS).json()["receipt"] == applied.json()
        outcome = reopened.get(f"/workspace/api/runs/{task_id}", headers=OP_HEADERS).json()["reviews"]
        assert outcome[0]["status"] == "EXECUTED"
        assert outcome[0]["executed_at"] == applied.json()["executed_at"]
        assert "decision" not in outcome[0] and "receipt" not in outcome[0]


@pytest.mark.parametrize(("path", "wrong_headers"), [
    ("/workspace/api/runs", REV_HEADERS),
    ("/workspace/api/runs/task-not-found", REV_HEADERS),
    ("/workspace/api/reviews", OP_HEADERS),
    ("/workspace/api/reviews/review-not-found", OP_HEADERS),
    ("/workspace/api/events", {"X-EduFlow-Event-Token": OP_TOKEN}),
    ("/workspace/api/examples", {"X-EduFlow-Event-Token": OP_TOKEN}),
])
def test_workspace_views_enforce_role_at_the_http_boundary(seeded_workspace, path, wrong_headers):
    with TestClient(app) as client:
        for headers in ({}, wrong_headers):
            response = client.get(path, headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "FORBIDDEN"



def test_review_uses_pinned_evidence_and_stale_execution_writes_nothing(seeded_workspace):
    db, _, current = seeded_workspace
    with TestClient(app) as client:
        intake = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS).json()
        run = wait_for_run(client, intake["receipt"]["task_id"])
        approval_id = run["reviews"][0]["approval_id"]
        path = f"/workspace/api/reviews/{approval_id}"
        approval = client.get(path, headers=REV_HEADERS).json()["approval"]
        response = client.post(
            f"/approvals/{approval_id}/decision", headers=REV_HEADERS,
            json={"action_id": approval["action_id"], "idempotency_key": "workspace-stale", "decision": "APPROVE"},
        )
        assert response.status_code == 200
        newer = make_event_data(
            event_id="workspace-newer", idempotency_key="workspace-newer", submission_revision=3,
            content_ref="workspace-content-r3",
        )
        seed_submission(db, newer, with_recipient=False, evidence_text="Later learner correction.")

        response = client.post(f'/actions/{approval["action_id"]}/execute', headers=REV_HEADERS)
        assert response.status_code == 409 and response.json()["error"]["code"] == "STALE_TARGET"
        view = client.get(path, headers=REV_HEADERS).json()
        assert view["grading_input"]["submission_revision"] == 2
        assert view["grading_input"]["submission_evidence"] == {"line-1": "The corrected answer shows its work."}
        assert view["receipt"] is None
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)]


def test_workspace_guide_serves_its_language_module_without_loosening_csp(seeded_workspace):
    with TestClient(app) as client:
        page = client.get("/workspace")
        assert 'lang="zh-CN"' in page.text
        assert 'href="#/guide"' in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        assert client.get("/workspace/assets/i18n.js").status_code == 200
        assert client.get("/workspace/assets/unknown.js").status_code in (404, 422)
        assert client.get("/workspace/api/reviews").status_code == 403
