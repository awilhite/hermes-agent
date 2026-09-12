"""Exact-packet Ready authorization domain tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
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
    } <= columns


def _packet_connection(tmp_path: Path, *, reverse: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, tenant TEXT,
            project_id TEXT, workspace_kind TEXT, workspace_path TEXT, skills TEXT,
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
        "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "task", "Title", "Body", "worker", "tenant", "project", "scratch",
            None, '["a","b"]', "model", "provider", "high", 120, 2, 1, 6,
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
