"""Exact-packet Ready authorization domain tests."""

from __future__ import annotations

import concurrent.futures
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_ready_authorization import compute_ready_packet_digest


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_ready_authorization_columns_are_additive(kanban_home):
    with kbc.connect_closing() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
    assert {
        "ready_authorization_digest",
        "ready_authorized_at",
        "ready_authorized_by",
        "ready_authorization_source",
        "ready_authorization_event_id",
        "owner_authorization_receipt",
    } <= columns


def test_owner_authorization_column_migrates_legacy_board(kanban_home):
    with kbc.connect_closing() as conn:
        conn.execute("ALTER TABLE tasks DROP COLUMN owner_authorization_receipt")
        conn.commit()
        assert "owner_authorization_receipt" not in {
            row["name"] for row in conn.execute("PRAGMA table_info(tasks)")
        }
    kb.init_db()
    with kbc.connect_closing() as conn:
        assert "owner_authorization_receipt" in {
            row["name"] for row in conn.execute("PRAGMA table_info(tasks)")
        }


def _packet_connection(tmp_path: Path, *, reverse: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, tenant TEXT,
            project_id TEXT, workspace_kind TEXT, workspace_path TEXT, branch_name TEXT,
            skills TEXT,
            model_override TEXT, provider_override TEXT, reasoning_effort TEXT,
            max_runtime_seconds INTEGER, max_retries INTEGER, goal_mode INTEGER,
            goal_max_turns INTEGER, workflow_template_id TEXT, current_step_key TEXT,
            completion_contract TEXT
        );
        CREATE TABLE task_links (parent_id TEXT, child_id TEXT);
        CREATE TABLE task_attachments (
            id INTEGER PRIMARY KEY, task_id TEXT, filename TEXT, stored_path TEXT,
            content_type TEXT, size INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "task", "Title", "Body", "worker", "tenant", "project", "scratch",
            None, "approved-branch", '["a","b"]', "model", "provider", "high", 120, 2, 1, 6,
            "workflow", "step", "durable-result",
        ),
    )
    parent_rows = [("parent-b", "task"), ("parent-a", "task")]
    if reverse:
        parent_rows.reverse()
    conn.executemany("INSERT INTO task_links VALUES (?, ?)", parent_rows)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    attachment_rows = [
        (2, "task", "second.txt", str(second), "text/plain", 6),
        (1, "task", "first.txt", str(first), "text/plain", 5),
    ]
    if reverse:
        attachment_rows.reverse()
    conn.executemany("INSERT INTO task_attachments VALUES (?, ?, ?, ?, ?, ?)", attachment_rows)
    return conn


def test_packet_digest_is_stable_across_database_row_order(tmp_path):
    first_conn = _packet_connection(tmp_path, reverse=False)
    second_conn = _packet_connection(tmp_path, reverse=True)
    try:
        first = compute_ready_packet_digest(first_conn, "task")
        second = compute_ready_packet_digest(second_conn, "task")
    finally:
        first_conn.close()
        second_conn.close()
    assert first.reason is None
    assert second.reason is None
    assert first.digest == second.digest


def test_packet_digest_fails_closed_when_attachment_bytes_are_missing(tmp_path):
    conn = _packet_connection(tmp_path, reverse=False)
    (tmp_path / "first.txt").unlink()
    try:
        result = compute_ready_packet_digest(conn, "task")
    finally:
        conn.close()
    assert result.digest is None
    assert result.reason == "attachment_unreadable"


def test_packet_digest_fails_closed_when_declared_size_is_wrong(tmp_path):
    conn = _packet_connection(tmp_path, reverse=False)
    conn.execute("UPDATE task_attachments SET size = 999 WHERE id = 1")
    try:
        result = compute_ready_packet_digest(conn, "task")
    finally:
        conn.close()
    assert result.digest is None
    assert result.reason == "attachment_size_mismatch"


def _create_authorized_task(conn, title="Authorized", **kwargs):
    task_id = kb.create_task(conn, title=title, **kwargs)
    with kb.write_txn(conn):
        kb.authorize_ready_in_txn(
            conn, task_id, actor="test-owner", source="interactive-session",
        )
    return task_id


@pytest.mark.parametrize(
    ("field", "mutate"),
    [
        ("assignee", lambda conn, task_id: kb.assign_task(conn, task_id, "reviewer")),
        (
            "model_override",
            lambda conn, task_id: kb.set_model_override(
                conn, task_id, "gpt-test", provider="openai"
            ),
        ),
        (
            "reasoning_effort",
            lambda conn, task_id: kb.set_reasoning_effort(conn, task_id, "high"),
        ),
    ],
)
def test_execution_control_mutation_revokes_authorization(kanban_home, field, mutate):
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee="worker")
        mutate(conn, task_id)
        row = conn.execute(
            "SELECT status, ready_authorization_digest, ready_authorization_needed "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? "
            "AND kind = 'authorization_revoked' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    assert tuple(row) == ("todo", None, 1)
    assert json.loads(event["payload"])["changed_fields"] == (
        ["model_override", "provider_override"]
        if field == "model_override" else [field]
    )


def test_setting_same_execution_control_preserves_authorization(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee="worker")
        digest = conn.execute(
            "SELECT ready_authorization_digest FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()[0]
        assert kb.assign_task(conn, task_id, "worker") is True
        row = conn.execute(
            "SELECT status, ready_authorization_digest FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    assert tuple(row) == ("ready", digest)


def test_default_assignee_change_revokes_before_dispatch(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee=None)
        assert kbd._apply_default_assignee(
            conn, task_id, "default-worker", dry_run=False,
        ) is True
        row = conn.execute(
            "SELECT status, assignee, ready_authorization_digest "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    assert tuple(row) == ("todo", "default-worker", None)


def test_parent_link_and_unlink_each_revoke_authorization(kanban_home):
    with kbc.connect_closing() as conn:
        parent_id = kb.create_task(conn, title="Parent")
        child_id = _create_authorized_task(conn, "Child")
        kb.link_tasks(conn, parent_id, child_id)
        assert kb.get_task(conn, child_id).status == "todo"
        with kb.write_txn(conn):
            kb.authorize_ready_in_txn(
                conn, child_id, actor="test-owner", source="interactive-session",
            )
        assert kb.unlink_tasks(conn, parent_id, child_id) is True
        payloads = [
            json.loads(row["payload"])
            for row in conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? "
                "AND kind = 'authorization_revoked' ORDER BY id",
                (child_id,),
            ).fetchall()
        ]
    assert len(payloads) == 2
    assert all(payload["changed_fields"] == ["direct_parents"] for payload in payloads)


def test_attachment_add_and_delete_each_revoke_authorization(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn)
        attachment_id = kb.store_attachment_bytes(
            conn, task_id, "evidence.txt", b"evidence", content_type="text/plain",
        )
        assert kb.get_task(conn, task_id).status == "todo"
        with kb.write_txn(conn):
            kb.authorize_ready_in_txn(
                conn, task_id, actor="test-owner", source="interactive-session",
            )
        assert kb.delete_attachment(conn, attachment_id) is not None
        payloads = [
            json.loads(row["payload"])
            for row in conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? "
                "AND kind = 'authorization_revoked' ORDER BY id",
                (task_id,),
            ).fetchall()
        ]
    assert len(payloads) == 2
    assert all(payload["changed_fields"] == ["attachments"] for payload in payloads)


def _enable_ready_authorization(board="default"):
    kb.write_board_metadata(board, ready_authorization_required=True)


def _owner_grant(owner_type="project", decision="active", **overrides):
    grant = {
        "owner_ref": "Projects/Synthetic.md",
        "owner_type": owner_type,
        "authorization_event": "release-1",
        "decision": decision,
        "authorized_at": 1_700_000_000,
        "expires_at": 4_000_000_000,
        "revoked_at": None,
    }
    grant.update(overrides)
    return grant


def test_missing_authorization_rejects_before_run(kanban_home):
    _enable_ready_authorization()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Not approved", assignee="worker")
        assert kb.claim_task(conn, task_id, board="default") is None
        row = conn.execute(
            "SELECT status, ready_authorization_needed FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        runs = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? "
            "AND kind = 'claim_rejected' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    assert tuple(row) == ("todo", 1)
    assert runs == 0
    assert json.loads(event["payload"])["reason"] == "authorization_required"


def test_accepted_claim_links_to_exact_authorization_event(kanban_home):
    _enable_ready_authorization()
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee="worker")
        receipt = conn.execute(
            "SELECT ready_authorization_digest, ready_authorization_event_id "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        assert kb.claim_task(conn, task_id, board="default") is not None
        claimed = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claimed'",
            (task_id,),
        ).fetchone()
    payload = json.loads(claimed["payload"])
    assert payload["ready_authorization_digest"] == receipt["ready_authorization_digest"]
    assert payload["ready_authorization_event_id"] == receipt["ready_authorization_event_id"]


def test_two_claimers_create_one_run_and_one_claim_event(kanban_home):
    _enable_ready_authorization()
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee="worker")

    def claim_once(index):
        with kbc.connect_closing() as thread_conn:
            return kb.claim_task(
                thread_conn, task_id, board="default", claimer=f"worker:{index}",
            ) is not None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim_once, range(2)))
    with kbc.connect_closing() as conn:
        runs = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
        claims = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'claimed'",
            (task_id,),
        ).fetchone()[0]
    assert sum(results) == 1
    assert runs == 1
    assert claims == 1


def test_stale_packet_never_invokes_worker_launcher(kanban_home, monkeypatch):
    _enable_ready_authorization()
    with kbc.connect_closing() as conn:
        task_id = _create_authorized_task(conn, assignee="worker")
        conn.execute("UPDATE tasks SET body = 'out-of-band change' WHERE id = ?", (task_id,))
        conn.commit()
        spawned = []
        monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
        monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {})
        result = kbd.dispatch_once(
            conn,
            board="default",
            spawn_fn=lambda task, workspace: spawned.append(task.id),
            reconcile_orphans=False,
        )
        runs = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
    assert spawned == []
    assert result.spawned == []
    assert runs == 0


def test_owner_policy_defaults_off_and_implies_exact_packet_gate(kanban_home):
    assert kb.read_board_metadata("default")["owner_authorization_required"] is False
    kb.write_board_metadata("default", owner_authorization_required=True)
    assert kb.ready_authorization_required("default") is True


@pytest.mark.parametrize(
    ("owner_type", "decision"),
    [("project", "active"), ("standing_system", "actionable")],
)
def test_valid_owner_receipt_permits_claim(kanban_home, owner_type, decision):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Authorized owner", assignee="worker")
        with kb.write_txn(conn):
            kb.authorize_ready_in_txn(
                conn,
                task_id,
                actor="release-controller",
                source="owner-authority",
                owner_authorization=_owner_grant(owner_type, decision),
            )
        assert kb.claim_task(conn, task_id, board="default") is not None
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claimed'",
            (task_id,),
        ).fetchone()
    owner = json.loads(event["payload"])["owner_authorization"]
    assert owner["owner_type"] == owner_type
    assert owner["decision"] == decision
    assert len(owner["packet_digest"]) == 64


@pytest.mark.parametrize(
    ("grant", "reason"),
    [
        (_owner_grant(decision="ready"), "owner_authorization_inactive"),
        (
            _owner_grant(revoked_at=1_700_000_001),
            "owner_authorization_revoked",
        ),
    ],
)
def test_invalid_owner_receipt_creates_no_run_or_worker(
    kanban_home, monkeypatch, grant, reason,
):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Rejected owner", assignee="worker")
        with kb.write_txn(conn):
            kb.authorize_ready_in_txn(
                conn,
                task_id,
                actor="release-controller",
                source="owner-authority",
                owner_authorization=grant,
            )
        spawned = []
        monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
        monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {})
        result = kbd.dispatch_once(
            conn,
            board="default",
            spawn_fn=lambda task, workspace: spawned.append(task.id),
            reconcile_orphans=False,
        )
        runs = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
        rejected = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? "
            "AND kind = 'claim_rejected' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    assert spawned == []
    assert result.spawned == []
    assert runs == 0
    assert json.loads(rejected["payload"])["reason"] == reason


def test_packet_revocation_clears_owner_receipt(kanban_home):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Mutable", assignee="worker")
        with kb.write_txn(conn):
            kb.authorize_ready_in_txn(
                conn,
                task_id,
                actor="release-controller",
                source="owner-authority",
                owner_authorization=_owner_grant(),
            )
        kb.assign_task(conn, task_id, "reviewer")
        row = conn.execute(
            "SELECT ready_authorization_digest, owner_authorization_receipt "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    assert tuple(row) == (None, None)


def test_owner_release_atomically_promotes_and_records_receipt(kanban_home):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Held", assignee="worker")
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (task_id,))
        conn.commit()
        ok, reason = kb.authorize_owner_ready(
            conn,
            task_id,
            actor="release-controller",
            source="vault-project",
            owner_authorization=_owner_grant(),
            board="default",
        )
        row = conn.execute(
            "SELECT status, ready_authorization_digest, owner_authorization_receipt "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        events = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (task_id,),
        ).fetchall()
    assert (ok, reason) == (True, None)
    assert row["status"] == "ready"
    assert row["ready_authorization_digest"]
    assert json.loads(row["owner_authorization_receipt"])["packet_digest"] == row[
        "ready_authorization_digest"
    ]
    assert [event["kind"] for event in events][-2:] == [
        "promoted_owner_authorized", "ready_authorized",
    ]
