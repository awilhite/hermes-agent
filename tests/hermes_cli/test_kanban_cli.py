"""Tests for the kanban CLI surface (hermes_cli.kanban)."""

from __future__ import annotations

import argparse
import json
import os
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# Workspace flag parsing
# ---------------------------------------------------------------------------







# ---------------------------------------------------------------------------
# run_slash smoke tests (end-to-end via the same entry both CLI and gateway use)
# ---------------------------------------------------------------------------



def test_kanban_list_json_includes_session_id(kanban_home):
    """JSON output exposes `session_id` so external clients (Scarf, web
    dashboards) don't need a side query to filter by chat session."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect() as conn:
        kb.create_task(
            conn, title="acp task", assignee="alice", session_id="acp-x"
        )
    raw = kc.run_slash("list --json")
    payload = json.loads(raw)
    assert any(
        row.get("title") == "acp task"
        and row.get("session_id") == "acp-x"
        for row in payload
    )


def test_kanban_show_text_renders_graph_with_open_connection(kanban_home):
    with kbc.connect_closing() as conn:
        parent_id = kb.create_task(conn, title="parent task")
        child_id = kb.create_task(conn, title="child task")
        kb.link_tasks(conn, parent_id=parent_id, child_id=child_id)

    output = kc.run_slash(f"show {child_id}")

    assert f"Task {child_id}: child task" in output
    assert f"parents:   {parent_id}" in output
    assert "Cannot operate on a closed database" not in output


def test_authorize_ready_command_consumes_owner_receipt_file(kanban_home, tmp_path):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Controller release", assignee="worker")
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (task_id,))
        conn.commit()
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps({
        "owner_ref": "Projects/Synthetic.md",
        "owner_type": "project",
        "authorization_event": "release-1",
        "decision": "active",
        "authorized_at": 1_700_000_000,
        "expires_at": 4_000_000_000,
        "revoked_at": None,
    }))

    output = kc.run_slash(
        f"authorize-ready {task_id} --receipt {receipt} --actor release-controller --json"
    )

    assert json.loads(output) == {"ok": True, "task_id": task_id, "status": "ready"}
    with kbc.connect_closing() as conn:
        row = conn.execute(
            "SELECT status, owner_authorization_receipt FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    assert row["status"] == "ready"
    assert json.loads(row["owner_authorization_receipt"])["owner_ref"] == "Projects/Synthetic.md"


def test_authorize_ready_command_fails_closed_on_invalid_receipt(kanban_home, tmp_path):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Invalid release", assignee="worker")
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (task_id,))
        conn.commit()
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"owner_type":"project"}')

    output = kc.run_slash(f"authorize-ready {task_id} --receipt {receipt}")

    assert "owner_authorization_invalid" in output
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, task_id).status == "todo"


def test_revoke_authorization_command_holds_ready_task(kanban_home):
    kb.write_board_metadata("default", owner_authorization_required=True)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Owner deactivated", assignee="worker")
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (task_id,))
        ok, reason = kb.authorize_owner_ready(
            conn, task_id, actor="controller", source="owner-authority-controller",
            owner_authorization={
                "owner_ref": "Projects/Synthetic.md",
                "owner_type": "project",
                "authorization_event": "release-1",
                "decision": "active",
                "authorized_at": 1_700_000_000,
                "expires_at": 4_000_000_000,
                "revoked_at": None,
            },
        )
        assert ok, reason
        conn.commit()

    output = kc.run_slash(
        f"revoke-authorization {task_id} --reason owner_not_active "
        "--actor vault-project-controller --json"
    )
    repeated = kc.run_slash(
        f"revoke-authorization {task_id} --reason owner_not_active "
        "--actor vault-project-controller --json"
    )

    assert json.loads(output) == {"ok": True, "task_id": task_id, "status": "todo"}
    assert json.loads(repeated) == {"ok": True, "task_id": task_id, "status": "todo"}
    with kbc.connect_closing() as conn:
        row = conn.execute(
            "SELECT status, ready_authorization_digest, owner_authorization_receipt "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = "
            "'authorization_revoked' ORDER BY id DESC LIMIT 1", (task_id,),
        ).fetchone()
    assert row["status"] == "todo"
    assert row["ready_authorization_digest"] is None
    assert row["owner_authorization_receipt"] is None
    payload = json.loads(event["payload"])
    assert payload["reason"] == "owner_not_active"
    assert payload["actor"] == "vault-project-controller"


def test_board_override_is_isolated_per_concurrent_call(kanban_home, monkeypatch):
    kb.create_board("alpha")
    kb.create_board("beta")

    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)

    barrier = threading.Barrier(2)
    original_init_db = kb.init_db

    def slow_init_db(*args, **kwargs):
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass
        return original_init_db(*args, **kwargs)

    monkeypatch.setattr(kb, "init_db", slow_init_db)

    failures: list[str] = []

    def worker(board: str, title: str) -> None:
        args = parser.parse_args(["kanban", "--board", board, "create", title])
        rc = kc.kanban_command(args)
        if rc != 0:
            failures.append(f"{board}:{rc}")

    t1 = threading.Thread(target=worker, args=("alpha", "alpha-task"))
    t2 = threading.Thread(target=worker, args=("beta", "beta-task"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert failures == []

    with kbc.connect_closing(board="alpha") as conn:
        alpha_titles = [row.title for row in kb.list_tasks(conn, limit=100)]
    with kbc.connect_closing(board="beta") as conn:
        beta_titles = [row.title for row in kb.list_tasks(conn, limit=100)]

    assert alpha_titles == ["alpha-task"]
    assert beta_titles == ["beta-task"]


# ---------------------------------------------------------------------------
# Integration with the COMMAND_REGISTRY
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# reclaim + reassign CLI smoke tests
# ---------------------------------------------------------------------------

def test_run_slash_reclaim_running_task(kanban_home):
    import re
    import time
    import secrets
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    out1 = kc.run_slash("create 'stuck worker task' --assignee broken-model")
    m = re.search(r"(t_[a-f0-9]+)", out1)
    assert m
    tid = m.group(1)

    # Simulate a running claim outside TTL.
    conn = kbc.connect()
    try:
        lock = secrets.token_hex(4)
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "worker_pid=? WHERE id=?",
            (lock, int(time.time()) + 3600, 4242, tid),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'running', ?, ?, ?, ?)",
            (tid, lock, int(time.time()) + 3600, 4242, int(time.time())),
        )
        rid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (rid, tid))
        conn.commit()
    finally:
        conn.close()

    out = kc.run_slash(f"reclaim {tid} --reason 'test'")
    assert "Reclaimed" in out, out
    # Status back to ready.
    out2 = kc.run_slash(f"show {tid}")
    assert "ready" in out2.lower()




# ---------------------------------------------------------------------------
# /kanban specify — slash surface (same entry point CLI + gateway use)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# /kanban help / no-args / unknown-action UX (issue #21794)
# ---------------------------------------------------------------------------
