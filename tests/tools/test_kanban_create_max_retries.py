"""A commissioning owner's native create must be able to preserve its one-attempt limit."""
import json

import pytest


@pytest.fixture
def board(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn, kb


def test_create_forwards_max_retries(board):
    from tools import kanban_tools as kt
    conn, kb = board
    result = json.loads(kt._handle_create(dict(title="child", assignee="project", max_retries=1)))
    assert result["ok"], result
    assert kb.get_task(conn, result["task_id"]).max_retries == 1


def test_create_without_max_retries_stays_inherited(board):
    from tools import kanban_tools as kt
    conn, kb = board
    result = json.loads(kt._handle_create(dict(title="child", assignee="project")))
    assert result["ok"], result
    assert kb.get_task(conn, result["task_id"]).max_retries is None


@pytest.mark.parametrize("bad", [0, -5])
def test_non_positive_max_retries_is_refused_before_any_row(board, bad):
    """The tool route enforces the CLI's lower bound: >= 1 or omitted."""
    from tools import kanban_tools as kt
    conn, _kb = board
    before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    result = json.loads(kt._handle_create(dict(title="child", assignee="project",
                                               max_retries=bad)))
    assert not result.get("ok") and "max_retries" in result.get("error", ""), result
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before
