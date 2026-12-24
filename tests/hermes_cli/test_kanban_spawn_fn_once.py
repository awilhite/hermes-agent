"""The dispatcher calls ``spawn_fn(task, workspace)`` with the legacy two-argument
contract exactly once per claim, through the real kanban store and dispatcher with the
assignee a real profile. ``spawn_fn`` is the dispatcher's own injection point for
starting a worker; the built-in spawn path receives the board pin directly."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.mark.parametrize("error", [ValueError("task has no assignee"), TypeError("bad goal_max_turns")])
def test_an_error_inside_spawn_is_not_retried(kanban_home, error):
    """A ``ValueError``/``TypeError`` raised INSIDE ``spawn_fn`` is a spawn failure and
    the dispatcher never calls the stub a second time."""
    calls = []

    def spawn_refuses(task, workspace):
        calls.append((task.id, workspace))
        raise error

    from hermes_cli.profiles import create_profile

    create_profile("worker", no_alias=True, no_skills=True, seed_model=False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        kbd.dispatch_once(conn, spawn_fn=spawn_refuses, failure_limit=5)
        outcomes = [r["outcome"] for r in conn.execute("SELECT outcome FROM task_runs WHERE task_id = ?", (tid,))]
    assert len(calls) == 1, f"spawn_fn ran {len(calls)} times"
    assert outcomes == ["spawn_failed"]


def test_two_arg_spawn_fn_dispatches_cleanly(kanban_home):
    """A legacy two-arg injected ``spawn_fn(task, workspace)`` must not fail the spawn
    with ``TypeError: got an unexpected keyword argument 'board'`` (which surfaced as a
    ``spawn_failed`` event and blocked the claim)."""
    from hermes_cli.profiles import create_profile

    create_profile("worker", no_alias=True, no_skills=True, seed_model=False)
    calls = []

    def spawn(task, workspace):
        calls.append((task.id, workspace))
        return 4242

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        res = kbd.dispatch_once(conn, spawn_fn=spawn, failure_limit=5)
        task_row = conn.execute("SELECT status, worker_pid FROM tasks WHERE id = ?", (tid,)).fetchone()
        events = [e.kind for e in kb.list_events(conn, tid)]
        outcomes = [r["outcome"] for r in conn.execute(
            "SELECT outcome FROM task_runs WHERE task_id = ?", (tid,))]

    assert len(calls) == 1, f"spawn_fn ran {len(calls)} times"
    assert res.spawned and res.spawned[0][0] == tid
    assert "spawn_failed" not in events
    assert outcomes == [None]  # run is live, not booked as spawn_failed
    assert task_row["status"] == "running"
    assert task_row["worker_pid"] == 4242


def test_default_spawn_receives_board_pin(kanban_home, monkeypatch):
    """The built-in spawn path still receives the board pin; injected stubs use the
    legacy two-argument contract without any signature probing."""
    from hermes_cli.profiles import create_profile

    create_profile("worker", no_alias=True, no_skills=True, seed_model=False)
    kb.create_board("second")
    seen = []

    def fake_default_spawn(task, workspace, board=None):
        seen.append((task.id, workspace, board))
        return 5151

    monkeypatch.setattr(kbd, "_default_spawn", fake_default_spawn)
    with kbc.connect(board="second") as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        res = kbd.dispatch_once(conn, board="second", failure_limit=5)

    assert len(seen) == 1
    assert seen[0][0] == tid
    assert seen[0][2] == "second"
    assert res.spawned and res.spawned[0][0] == tid
