"""The dispatcher calls ``spawn_fn(task, workspace, board=board)`` exactly once per claim, through the real
kanban store and dispatcher with the assignee a real profile. ``spawn_fn`` is the dispatcher's own injection
point for starting a worker; the test's one raises, as a spawn that fails does."""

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
def test_an_error_inside_spawn_is_not_retried_without_the_board(kanban_home, error):
    """A ``ValueError``/``TypeError`` raised INSIDE ``spawn_fn`` is a spawn failure, never a cue to call
    it again without ``board`` (which would place the worker on the default board instead of the one
    the task was claimed from)."""
    boards = []

    def spawn_refuses(task, workspace, board=None):
        boards.append(board)
        raise error

    from hermes_cli.profiles import create_profile

    create_profile("worker", no_alias=True, no_skills=True, seed_model=False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        kbd.dispatch_once(conn, spawn_fn=spawn_refuses, failure_limit=5)
        outcomes = [r["outcome"] for r in conn.execute("SELECT outcome FROM task_runs WHERE task_id = ?", (tid,))]
    assert len(boards) == 1, f"spawn_fn ran {len(boards)} times"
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


def test_call_spawn_fn_passes_board_only_when_accepted():
    """Board-aware callables still receive the board pin; two-arg callables never see it,
    and a ``TypeError`` raised INSIDE a spawn body is not mistaken for a signature error."""
    from hermes_cli.kanban_db_dispatch import _call_spawn_fn

    seen = []
    assert _call_spawn_fn(lambda t, w: (seen.append((t, w)) or 4242), "t1", "w1", "b1") == 4242
    assert seen == [("t1", "w1")]

    seen.clear()
    assert _call_spawn_fn(lambda t, w, board=None: (seen.append((t, w, board)) or 7), "t2", "w2", "b2") == 7
    assert seen == [("t2", "w2", "b2")]

    seen.clear()
    assert _call_spawn_fn(lambda t, w, **kw: (seen.append(kw.get("board")) or 9), "t3", "w3", "b3") == 9
    assert seen == ["b3"]

    def body_typeerror(task, workspace, board=None):
        raise TypeError("bad goal_max_turns")

    with pytest.raises(TypeError, match="bad goal_max_turns"):
        _call_spawn_fn(body_typeerror, "t4", "w4", None)
