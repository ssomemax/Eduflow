"""Exercise the opt-in approval adapters against temporary persistent stores."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import sqlite3
import subprocess
import sys

import httpx
import pytest

from eduflow.api.api import app
from eduflow.approval import service as approval_module
from eduflow.approval.errors import ApprovalServiceError

from test_approval_workflow import THREAD, TOKEN, a5, assert_no_effects, graph_request, install_worker, sql


def config(monkeypatch, db, checkpoint):
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.delenv("EDUFLOW_RETRIEVAL_INDEX", raising=False)
    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("EDUFLOW_REVIEWER_ID", "teacher-a5")
    monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", TOKEN)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


@asynccontextmanager
async def active_client():
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client


def choice(pending, *, value="APPROVE", key=None, **extra):
    return {"action_id": pending["action_id"], "decision": value,
            "idempotency_key": key or f"decision:{pending['action_id']}", **extra}


async def start_review(task):
    return await app.state.approval_application.workflow.start(graph_request(task), thread_id=THREAD)


@pytest.mark.asyncio
async def test_approval_http_uses_lifecycle_owned_review_and_authenticates_lookup(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    async with active_client() as client:
        pending = (await start_review(task)).pending
        path = f"/approvals/{pending['approval_id']}"
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            result = await client.get(path, headers=headers)
            assert result.status_code == 403 and result.json()["error"]["code"] == "FORBIDDEN"
        result = await client.get(path, headers=AUTH)
        assert result.status_code == 200
        assert result.json()["proposal"] == pending["proposal"]
    assert_no_effects(db)


@pytest.mark.asyncio
async def test_approval_http_retains_decision_when_checkpoint_write_fails(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    calls = install_worker(monkeypatch)
    async with active_client() as client:
        pending = (await start_review(task)).pending
        path = f"/approvals/{pending['approval_id']}"
        saver = app.state.worker_graph.checkpointer

        async def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("PRIVATE_CHECKPOINT_SENTINEL")

        with monkeypatch.context() as patch:
            patch.setattr(saver, "aput", unavailable)
            response = await client.post(path + "/decision", json=choice(pending), headers=AUTH)
        assert response.status_code == 503
        body = response.json()
        assert body["decision_committed"] is True
        assert body["continuation_error"]["code"] == "CHECKPOINT_UNAVAILABLE"
        assert "PRIVATE_CHECKPOINT_SENTINEL" not in response.text
        assert sql(db, "SELECT decision_id FROM approval_decisions") == [(body["decision"]["decision_id"],)]
        recovered = await client.post(path + "/review/recover", headers=AUTH)
        assert recovered.status_code == 200 and recovered.json()["pending_approval_id"] != pending["approval_id"]
        assert calls == [task.task_id]
        assert_no_effects(db)


@pytest.mark.asyncio
async def test_approval_http_replay_races_and_effects(a5, tmp_path, monkeypatch, caplog):
    db, task, _, _ = a5
    checkpoint = tmp_path / "checkpoint.sqlite"
    config(monkeypatch, db, checkpoint)
    calls = install_worker(monkeypatch)
    async with active_client() as client:
        first = (await start_review(task)).pending
        approval = f"/approvals/{first['approval_id']}"
        execute = f"/actions/{first['action_id']}/execute"
        for body, code in [
            (choice(first, reviewer_id=TOKEN), "INVALID_INPUT"),
            (choice(first, thread_id="unrelated"), "INVALID_INPUT"),
            (choice(first, decision_id="fabricated"), "INVALID_INPUT"),
            (choice(first, value="REJECT"), "INVALID_INPUT"),
            (choice({**first, "action_id": "unrelated"}), "INVALID_REVIEW_RESUME"),
        ]:
            result = await client.post(approval + "/decision", json=body, headers=AUTH)
            assert result.json()["error"]["code"] == code
            assert TOKEN not in result.text
        result = await client.post(execute, headers=AUTH)
        assert result.json()["error"]["code"] == "APPROVAL_REQUIRED"
        assert sql(db, "SELECT * FROM approval_decisions") == []
        assert_no_effects(db)

        barrier = asyncio.Barrier(2)

        async def record():
            await barrier.wait()
            return await client.post(approval + "/decision", json=choice(first), headers=AUTH)

        left, right = await asyncio.gather(record(), record())
        assert left.status_code == right.status_code == 200 and left.json() == right.json()
        assert left.json()["decision"]["reviewer_id"] == "teacher-a5"
        assert sql(db, "SELECT decision FROM approval_decisions") == [("APPROVE",)]
        assert_no_effects(db)
        denied = await client.post(approval + "/decision", json=choice(first))
        assert denied.status_code == 403
        changed = await client.post(approval + "/decision", json=choice(first, comment="different"), headers=AUTH)
        assert changed.status_code == 409 and changed.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        pending = left.json()["review"]
        fake = await client.post(approval + "/review/recover", json={"resume": True}, headers=AUTH)
        assert fake.status_code == 422
        malformed_execute = await client.post(execute, json={"approved": True}, headers=AUTH)
        assert malformed_execute.status_code == 422
        assert_no_effects(db)

        async def run():
            await barrier.wait()
            return await client.post(execute, headers=AUTH)

        receipt, replay = await asyncio.gather(run(), run())
        assert receipt.status_code == replay.status_code == 200 and receipt.json() == replay.json()
        assert (await client.post(execute)).json()["error"]["code"] == "FORBIDDEN"
        assert sql(db, "SELECT grade_revision,score FROM recorded_grades") == [(1, 100.0)]
        feedback = {"action_id": pending["pending_action_id"]}
        terminal = await client.post(
            f"/approvals/{pending['pending_approval_id']}/decision",
            json=choice(feedback, value="REJECT", reason="Declined synthetic feedback"), headers=AUTH,
        )
        assert terminal.status_code == 200 and terminal.json()["review"]["pending_approval_id"] is None
        denied = await client.post(f"/actions/{feedback['action_id']}/execute", headers=AUTH)
        assert denied.json()["error"]["code"] == "INVALID_APPROVAL_STATE"
        assert sql(db, "SELECT count(*) FROM approval_execution_receipts") == [(1,)]
        assert sql(db, "SELECT count(*) FROM simulated_deliveries") == [(0,)]
        assert sql(db, "SELECT count(*) FROM approval_audit WHERE event_type='EXECUTED'") == [(1,)]
        assert calls == [task.task_id]
    assert TOKEN not in caplog.text
    assert all(TOKEN.encode() not in path.read_bytes() for path in (db, checkpoint))


@pytest.mark.asyncio
async def test_approval_http_replaces_feedback_then_requires_fresh_decision(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    async with active_client() as client:
        grade = (await start_review(task)).pending
        result = await client.post(f"/approvals/{grade['approval_id']}/decision",
                                   json=choice(grade, value="REJECT", reason="Grade declined"), headers=AUTH)
        pending_id = result.json()["review"]["pending_approval_id"]
        path = f"/approvals/{pending_id}"
        original = (await client.get(path, headers=AUTH)).json()
        body = {"original_action_id": original["action_id"], "edited_body": "  Exact edited feedback.\n",
                "idempotency_key": "replace-1"}
        assert (await client.post(path + "/replacement", json=body)).status_code == 403
        edited = await client.post(path + "/replacement", json=body, headers=AUTH)
        assert edited.status_code == 200
        replacement = edited.json()
        assert replacement["approval_id"] != pending_id and replacement["status"] == "PENDING_APPROVAL"
        assert (await client.get(path, headers=AUTH)).json()["proposal"] == original["proposal"]
        assert (await client.get(path, headers=AUTH)).json()["status"] == "REJECTED"
        assert (await client.post(path + "/replacement", json=body, headers=AUTH)).json() == replacement
        action_path = f"/actions/{replacement['action_id']}/execute"
        assert (await client.post(action_path, headers=AUTH)).json()["error"]["code"] == "APPROVAL_REQUIRED"
        assert_no_effects(db)
        current = await client.post(path + "/review/recover", headers=AUTH)
        assert current.json()["pending_approval_id"] == replacement["approval_id"]
        decision_url = f"/approvals/{replacement['approval_id']}/decision"
        assert (await client.post(decision_url, json=choice(replacement), headers=AUTH)).status_code == 200
        assert_no_effects(db)
        receipt = await client.post(action_path, headers=AUTH)
        assert receipt.status_code == 200 and (await client.post(action_path, headers=AUTH)).json() == receipt.json()
        assert sql(db, "SELECT action_id,body FROM simulated_deliveries") == [
            (replacement["action_id"], body["edited_body"]),
        ]
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)]


@pytest.mark.asyncio
async def test_precommit_failure_and_stale_target_are_distinct(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    async with active_client() as client:
        pending = (await start_review(task)).pending
        path = f"/approvals/{pending['approval_id']}/decision"
        sql(db, """CREATE TRIGGER reject_audit BEFORE INSERT ON approval_audit WHEN NEW.event_type='APPROVED'
                    BEGIN SELECT RAISE(ABORT, 'PRIVATE_DB_SENTINEL'); END""")
        failed = await client.post(path, json=choice(pending), headers=AUTH)
        assert failed.status_code == 503 and failed.json()["error"]["code"] == "PERSISTENCE_UNAVAILABLE"
        assert "decision_committed" not in failed.json() and "PRIVATE_DB_SENTINEL" not in failed.text
        assert sql(db, "SELECT count(*) FROM approval_decisions") == [(0,)]
        sql(db, "DROP TRIGGER reject_audit")
        assert (await client.post(path, json=choice(pending), headers=AUTH)).status_code == 200
        sql(db, "UPDATE approval_current_submissions SET submission_revision=2")
        stale = await client.post(f"/actions/{pending['action_id']}/execute", headers=AUTH)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "STALE_TARGET"
        assert stale.json()["error"]["correlation_id"] == pending["correlation_id"]
        assert sql(db, "SELECT status FROM approval_requests WHERE approval_id=?", pending["approval_id"]) == [("APPROVED",)]
        assert_no_effects(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", [True, False])
async def test_http_acknowledgement_loss_or_unknown_effect(a5, tmp_path, monkeypatch, readback):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    async with active_client() as client:
        pending = (await start_review(task)).pending
        assert (await client.post(f"/approvals/{pending['approval_id']}/decision",
                                  json=choice(pending), headers=AUTH)).status_code == 200
        approvals = app.state.approval_application.approvals
        lookup = approval_module._find_receipt
        committed = False

        def lose_ack(conn):
            nonlocal committed
            conn.commit()
            committed = True
            raise sqlite3.OperationalError("PRIVATE_ACK_SENTINEL")

        def lookup_or_fail(conn, action_id):
            if committed and not readback:
                raise sqlite3.OperationalError("PRIVATE_ACK_SENTINEL")
            return lookup(conn, action_id)

        action_path = f"/actions/{pending['action_id']}/execute"
        with monkeypatch.context() as patch:
            patch.setattr(approvals, "_commit_effect", lose_ack)
            patch.setattr(approval_module, "_find_receipt", lookup_or_fail)
            response = await client.post(action_path, headers=AUTH)
        assert "PRIVATE_ACK_SENTINEL" not in response.text
        outcome = await client.post(action_path, headers=AUTH)
        assert outcome.status_code == 200
        if readback:
            assert response.status_code == 200 and response.json() == outcome.json()
        else:
            assert response.status_code == 503 and response.json()["error"]["code"] == "EXECUTION_OUTCOME_UNKNOWN"
        assert sql(db, "SELECT grade_revision FROM recorded_grades") == [(1,)]
        assert sql(db, "SELECT count(*) FROM approval_execution_receipts") == [(1,)]


@pytest.mark.asyncio
async def test_missing_reviewer_configuration_fails_closed(a5, tmp_path, monkeypatch):
    db, _, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    monkeypatch.delenv("EDUFLOW_REVIEWER_TOKEN")
    with pytest.raises(ApprovalServiceError, check=lambda error: error.code == "PERSISTENCE_UNAVAILABLE"):
        async with active_client():
            pytest.fail("Partially configured reviewer must not start")
    monkeypatch.delenv("EDUFLOW_REVIEWER_ID")
    async with active_client() as client:
        response = await client.get("/approvals/unknown", headers=AUTH)
        assert response.status_code == 503 and response.json()["error"]["code"] == "PERSISTENCE_UNAVAILABLE"
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    monkeypatch.delenv("EDUFLOW_CHECKPOINT_DB")
    with pytest.raises(ApprovalServiceError, check=lambda error: error.code == "PERSISTENCE_UNAVAILABLE"):
        async with active_client():
            pytest.fail("Configured approvals require a checkpoint database")
    assert_no_effects(db)


def cli(command, identity, *, body=None, token=TOKEN):
    env = {**os.environ, "EDUFLOW_CLI_REVIEWER_TOKEN": token}
    command = [sys.executable, "-B", "-m", "eduflow.cli", "approval", command, identity]
    result = subprocess.run(command, env=env, input=json.dumps(body) if body is not None else "",
                            capture_output=True, text=True, timeout=25)
    assert not result.stderr
    assert TOKEN not in result.stdout
    return result.returncode, json.loads(result.stdout)


@pytest.mark.asyncio
async def test_cli_and_http_replay_match_across_exclusive_process_ownership(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    calls = install_worker(monkeypatch)
    async with active_client() as client:
        pending = (await start_review(task)).pending
        original_id = pending["approval_id"]
        path = f"/approvals/{original_id}"
        http_view = (await client.get(path, headers=AUTH)).json()
    # Only launch the CLI once the API lifecycle has closed its saver.
    assert cli("get", original_id) == (0, http_view)
    denied = cli("get", original_id, token="wrong")
    assert denied[0] == 1 and denied[1]["error"]["code"] == "FORBIDDEN"
    payload = choice(pending)
    code, decided = cli("decide", original_id, body=payload)
    assert code == 0 and decided["decision_committed"] and decided["review"]["pending_approval_id"]
    assert_no_effects(db)
    async with active_client() as client:
        assert (await client.get(path, headers=AUTH)).json()["status"] == "APPROVED"
        assert_no_effects(db)
    code, receipt = cli("execute", pending["action_id"])
    assert code == 0 and receipt["effect"]["grade_revision"] == 1
    async with active_client() as client:
        assert (await client.post(path + "/decision", json=payload, headers=AUTH)).json() == decided
        assert (await client.post(f"/actions/{pending['action_id']}/execute", headers=AUTH)).json() == receipt
        recovered = await client.post(path + "/review/recover", headers=AUTH)
        assert recovered.json() == decided["review"]
    assert calls == [task.task_id]
    assert sql(db, "SELECT count(*) FROM approval_decisions") == [(1,)]
    assert sql(db, "SELECT count(*) FROM approval_execution_receipts") == [(1,)]
    assert sql(db, "SELECT grade_revision FROM recorded_grades") == [(1,)]
    assert sql(db, "SELECT count(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.asyncio
async def test_cli_edits_and_recovers_the_same_replacement_as_http(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    calls = install_worker(monkeypatch)
    async with active_client() as client:
        grade = (await start_review(task)).pending
        next_review = (await client.post(
            f"/approvals/{grade['approval_id']}/decision",
            json=choice(grade, value="REJECT", reason="Declined"), headers=AUTH,
        )).json()["review"]
    original_id = next_review["pending_approval_id"]
    edit = {"original_action_id": next_review["pending_action_id"], "idempotency_key": "cli-edit",
            "edited_body": "  CLI exact synthetic feedback.\n"}
    code, replacement = cli("replace", original_id, body=edit)
    assert code == 0 and replacement["status"] == "PENDING_APPROVAL"
    code, updated = cli("recover", original_id)
    assert code == 0 and updated["pending_approval_id"] == replacement["approval_id"]
    code, invalid = cli("decide", replacement["approval_id"], body=choice(replacement, reviewer_id=TOKEN))
    assert code == 1 and invalid["error"]["code"] == "INVALID_INPUT"
    assert_no_effects(db)
    async with active_client() as client:
        assert (await client.post(f"/approvals/{original_id}/replacement", json=edit, headers=AUTH)).json() == replacement
        assert (await client.post(f"/approvals/{original_id}/review/recover", headers=AUTH)).json() == updated
        original = (await client.get(f"/approvals/{original_id}", headers=AUTH)).json()
        assert original["status"] == "REJECTED" and original["proposal"]["payload"]["body"] != edit["edited_body"]
    assert_no_effects(db)
    assert calls == [task.task_id]


@pytest.mark.asyncio
async def test_application_shutdown_drains_owned_operations_after_caller_disconnect(a5, tmp_path, monkeypatch):
    db, task, _, _ = a5
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    closing = None
    release = asyncio.Event()
    try:
        pending = (await start_review(task)).pending
        application = app.state.approval_application
        saver = app.state.worker_graph.checkpointer
        entered = asyncio.Event()
        shutdown_entered = asyncio.Event()
        finished = asyncio.Event()
        original_recover = application.workflow.recover
        original_close = application.close

        async def held_recovery(*args, **kwargs):
            entered.set()
            await release.wait()
            result = await original_recover(*args, **kwargs)
            finished.set()
            return result

        async def tracked_close():
            shutdown_entered.set()
            await original_close()

        monkeypatch.setattr(application.workflow, "recover", held_recovery)
        monkeypatch.setattr(application, "close", tracked_close)
        caller = asyncio.create_task(application.recover(pending["approval_id"], token=TOKEN))
        await asyncio.wait_for(entered.wait(), timeout=5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.wait_for(shutdown_entered.wait(), timeout=5)
        assert not closing.done() and not finished.is_set()
        with pytest.raises(ApprovalServiceError, check=lambda error: error.code == "PERSISTENCE_UNAVAILABLE"):
            await application.get(pending["approval_id"], token=TOKEN)
        release.set()
        await asyncio.wait_for(closing, timeout=5)
        assert finished.is_set()
        with pytest.raises(ValueError):
            await saver.conn.execute("SELECT 1")
    finally:
        release.set()
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        elif not closing.done():
            await closing
    assert_no_effects(db)
