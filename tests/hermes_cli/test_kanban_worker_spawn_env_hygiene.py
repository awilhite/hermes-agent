"""The dispatcher's worker spawn env grants worker identity and drops delegated-child fences.

Regression: a dispatched worker observed ``HERMES_DELEGATED_CHILD_CONTEXT`` (inherited by a
fenced terminal/subprocess) and no ``HERMES_KANBAN_TASK``/``HERMES_KANBAN_RUN_ID``, so its
``kanban_complete`` was refused by ``_assert_not_delegated_child_mutation``. The spawn path
must always emit a clean dispatcher grant (TASK/RUN_ID/CLAIM_LOCK, no marker), even when the
process doing the spawning is itself inside a fenced descendant environment.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER


def _write_profile_configs(root: Path, profile: str) -> None:
    body = "model:\n  default: test-model\ntoolsets:\n  - kanban\n"
    (root / "config.yaml").write_text(body, encoding="utf-8")
    profile_home = root / "profiles" / profile
    profile_home.mkdir(parents=True)
    (profile_home / "config.yaml").write_text(body, encoding="utf-8")


def _capture_default_spawn_env(monkeypatch, tmp_path, *, parent_has_marker: bool):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd

    root = tmp_path / ".hermes"
    root.mkdir()
    _write_profile_configs(root, "w")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER, raising=False)
    # The runner checkout sits beside the real home manifest; do not let PATH
    # completion read it while exercising the spawn env.
    from terminal_backends import local as local_backend

    monkeypatch.setattr(local_backend, "_resolve_hermes_bin_dir", lambda: None)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()

    workspace = tmp_path / "ws"
    workspace.mkdir()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="spawn hygiene", assignee="w")
        claimed = kb.claim_task(conn, tid, ttl_seconds=120)
        assert claimed is not None and claimed.current_run_id is not None

    if parent_has_marker:
        # Simulate a dispatcher/subprocess whose own environment is fenced.
        monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, "1")
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_foreign_descendant")

    captured: dict = {}

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["env"] = dict(kwargs.get("env") or {})
            self.pid = 4242

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    kbd._default_spawn(claimed, str(workspace))
    return claimed, captured["env"], str(workspace)


@pytest.mark.parametrize("parent_has_marker", [False, True])
def test_default_spawn_env_has_worker_grant_and_no_delegated_marker(
    monkeypatch, tmp_path, parent_has_marker
):
    claimed, env, workspace = _capture_default_spawn_env(
        monkeypatch, tmp_path, parent_has_marker=parent_has_marker
    )

    assert env["HERMES_KANBAN_TASK"] == claimed.id
    assert env["HERMES_KANBAN_RUN_ID"] == str(claimed.current_run_id)
    assert env["HERMES_KANBAN_CLAIM_LOCK"] == claimed.claim_lock
    assert env["HERMES_KANBAN_WORKSPACE"] == workspace
    assert not any(k.upper() == DELEGATED_CHILD_ENV_MARKER for k in env), (
        f"spawned worker env still carries {DELEGATED_CHILD_ENV_MARKER}: "
        f"{[k for k in env if k.upper() == DELEGATED_CHILD_ENV_MARKER]}"
    )


def test_kanban_complete_succeeds_from_spawned_worker_env(monkeypatch, tmp_path):
    """The env the dispatcher hands a worker can close its card through ``kanban_complete``.

    Binding the captured spawn env (not the fenced terminal-descendant env) must not trip
    ``_assert_not_delegated_child_mutation``: the worker owns the card it was granted.
    """
    claimed, spawn_env, _workspace = _capture_default_spawn_env(
        monkeypatch, tmp_path, parent_has_marker=True
    )

    for key in list(os.environ):
        if key.startswith("HERMES_KANBAN_") or key.upper() == DELEGATED_CHILD_ENV_MARKER:
            monkeypatch.delenv(key, raising=False)
    for key in (
        DELEGATED_CHILD_ENV_MARKER,
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACE",
        "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_CLAIM_TTL_SECONDS",
        "HERMES_PROFILE",
        "HERMES_SESSION_SOURCE",
        "TERMINAL_CWD",
    ):
        if key in spawn_env:
            monkeypatch.setenv(key, spawn_env[key])

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    out = json.loads(kt._handle_complete({"summary": "spawn env hygiene verified"}))
    assert out.get("ok") is True, out
    assert out.get("task_id") == claimed.id
    with kbc.connect() as conn:
        done = kb.get_task(conn, claimed.id)
        assert done is not None and done.status == "done"


def _worker_context(tmp_path):
    return {
        "db": str(tmp_path / "kanban.db"), "task_id": "t_spawn", "board": "default",
        "run_id": 7, "claim_lock": "host:1", "workspace": str(tmp_path / "ws"),
        "workspaces_root": str(tmp_path / "workspaces"), "profile": "coder",
        "branch": None, "tenant": None, "goal_mode": False, "max_runtime_seconds": None,
    }


def test_worker_spawn_env_grants_claim_and_drops_inherited_delegated_marker(tmp_path):
    from types import SimpleNamespace

    from gateway.session_kanban import worker_spawn_env

    context = _worker_context(tmp_path)
    policy = SimpleNamespace(kanban_json=json.dumps(context))
    base = {"PATH": "/bin", "OTHER": "1", DELEGATED_CHILD_ENV_MARKER: "/fenced",
            "HERMES_KANBAN_TASK": "t_foreign"}
    env = worker_spawn_env(policy, base)

    assert env["HERMES_KANBAN_TASK"] == "t_spawn"
    assert env["HERMES_KANBAN_RUN_ID"] == "7"
    assert env["HERMES_KANBAN_CLAIM_LOCK"] == "host:1"
    assert env["HERMES_KANBAN_DB"] == str(tmp_path / "kanban.db")
    assert env["HERMES_KANBAN_WORKSPACE"] == str(tmp_path / "ws")
    assert env["HERMES_PROFILE"] == "coder"
    assert env["PATH"] == "/bin" and env["OTHER"] == "1"
    assert DELEGATED_CHILD_ENV_MARKER not in env

    plain = {"PATH": "/bin"}
    assert worker_spawn_env(SimpleNamespace(kanban_json=None), plain) is plain


def test_managed_worker_launch_execs_kanban_worker_with_grant(monkeypatch, tmp_path):
    """The managed worker process itself is spawned owning the card and without the
    launching gateway's delegated-child fence (visible before bind_worker_context)."""
    import sys
    import types
    from types import SimpleNamespace

    if "hermes_bootstrap" not in sys.modules:
        # Entry-point bootstrap activates the installed environment; the worker launch
        # logic under test does not depend on it (and the test guard forbids reading
        # the real install manifest when the repo lives under the guarded home).
        monkeypatch.setitem(sys.modules, "hermes_bootstrap", types.ModuleType("hermes_bootstrap"))
    from gateway import session_managed_worker as smw

    context = _worker_context(tmp_path)
    policy = SimpleNamespace(kanban_json=json.dumps(context), config=dict)
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_foreign")
    monkeypatch.setattr("gateway.session_detached_workers.detach_enabled", lambda _p: False)

    argv, env, detachable = smw._worker_launch(SimpleNamespace(profile_id="coder"), {}, policy)

    assert argv[1:] == ["-m", "agent.managed_worker"] and detachable is False
    assert env["HERMES_KANBAN_TASK"] == "t_spawn"
    assert env["HERMES_KANBAN_RUN_ID"] == "7"
    assert env["HERMES_KANBAN_CLAIM_LOCK"] == "host:1"
    assert env["PATH"] == os.environ["PATH"]
    assert DELEGATED_CHILD_ENV_MARKER not in env
