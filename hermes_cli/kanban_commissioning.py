"""Commissioning admission at native create.

The Move wrapper owns every commissioning refusal; native create loads it from
its real path and runs its checked ``open --prepare`` mode in the commissioner's
own process.  The prepared record is canonical; ``create_task`` freezes it on
the ``created`` event inside its existing ``write_txn``, never in the body.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

WRAPPER_PATH = Path(os.environ.get("HERMES_MOVE_WRAPPER") or "~/.hermes/scripts/move_child_card.py").expanduser()
_PREPARED_FIELDS = ("title", "body", "assignee", "priority", "parents", "max_retries", "skills",
                    "model", "provider", "max_runtime_seconds", "idempotency_key")
_REQUEST_FIELDS = ("child", "title", "why", "accept", "evidence", "context", "parents", "priority")
_LOCK = threading.Lock()
_CACHE: dict[tuple[str, int, int], Any] = {}


class CommissioningRefusal(ValueError):
    """A create that claims commissioning failed verification; nothing was written."""


def _refuse(message: str) -> CommissioningRefusal:
    return CommissioningRefusal(f"commissioning refused: {message}")


def _wrapper_message(out: str) -> str:
    return out.strip()[:300] or "wrapper refused without a message"


def _load(path: Path):
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
        spec = importlib.util.spec_from_file_location("_hermes_move_child_card", path)
        if spec is None or spec.loader is None:
            raise _refuse(f"cannot load the Move wrapper at {path}")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            raise _refuse(f"cannot load the Move wrapper at {path}: {exc}") from exc
        _CACHE.clear()
        _CACHE[key] = module
        return module


def _values(request: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(request, Mapping):
        raise _refuse("commissioning must be an object")
    unknown = sorted(set(request) - set(_REQUEST_FIELDS))
    if unknown:
        raise _refuse("unknown commissioning field(s): " + ", ".join(unknown))
    values: dict[str, Any] = {}
    for field in ("child", "title", "why", "accept", "evidence"):
        value = request.get(field)
        if not isinstance(value, str) or not value.strip():
            raise _refuse(f"commissioning.{field} must be non-empty text")
        values[field] = value
    context = request.get("context") or ""
    values["context"] = context
    parents = request.get("parents") or []
    if not isinstance(parents, (list, tuple)) or any(not isinstance(p, str) for p in parents):
        raise _refuse("commissioning.parents must be a list of task ids")
    values["parents"] = list(parents)
    priority = request.get("priority", 0)
    values["priority"] = priority
    return values


def run_prepare(request: Mapping[str, Any]) -> dict[str, Any]:
    """Run the real Move wrapper's checked preparation; return its record."""
    values = _values(request)
    if not WRAPPER_PATH.is_file():
        raise _refuse(f"the Move wrapper is not present at {WRAPPER_PATH}")
    module = _load(WRAPPER_PATH)
    if not callable(getattr(module, "main", None)):
        raise _refuse(f"the Move wrapper at {WRAPPER_PATH} exposes no checked main()")
    argv = ["move_child_card", "open", "--prepare", "--child", values["child"],
            "--title", values["title"], "--why", values["why"], "--accept", values["accept"],
            "--evidence", values["evidence"]]
    if values["context"]:
        argv += ["--context", values["context"]]
    for parent in values["parents"]:
        argv += ["--parent", parent]
    if values["priority"]:
        argv += ["--priority", str(values["priority"])]
    out = io.StringIO()
    with _LOCK:
        saved = sys.argv
        sys.argv = argv
        try:
            with contextlib.redirect_stdout(out):
                module.main()
        except SystemExit:
            raise _refuse(_wrapper_message(out.getvalue())) from None
        except CommissioningRefusal:
            raise
        except Exception as exc:
            raise _refuse(f"the Move wrapper could not be invoked: {exc}") from exc
        finally:
            sys.argv = saved
    text = out.getvalue().strip()
    try:
        prepared = json.loads(text.splitlines()[0]) if text else None
    except ValueError:
        prepared = None
    if not isinstance(prepared, dict) or prepared.get("state") != "prepared-only":
        raise _refuse("the Move wrapper exposes no checked prepare mode; refusing rather than "
                      "duplicating its policy")
    missing = [field for field in _PREPARED_FIELDS if field not in prepared]
    if missing:
        raise _refuse("the wrapper's prepared record is incomplete: " + ", ".join(missing))
    return prepared


def _bind(prepared: dict[str, Any], *, title: str, body: Optional[str], assignee: str,
          parents: tuple[str, ...], priority: int, max_retries: Optional[int],
          idempotency_key: Optional[str], skills: Optional[list[str]],
          model_override: Optional[str], provider_override: Optional[str],
          max_runtime_seconds: Optional[int], goal_mode: bool, triage: bool) -> dict[str, Any]:
    def mismatch(message: str) -> None:
        raise _refuse("the creating call does not match the wrapper's prepared record: " + message)

    if str(title).strip() != prepared["title"]:
        mismatch(f"title is not the prepared title {prepared['title']!r}")
    if body is not None and body != prepared["body"]:
        mismatch("body is not the prepared brief")
    if assignee != prepared["assignee"]:
        mismatch(f"assignee must be {prepared['assignee']!r}")
    if tuple(parents) != tuple(prepared["parents"]):
        mismatch("parents are not the prepared prerequisites")
    if priority != prepared["priority"]:
        mismatch("priority is not the prepared priority")
    if max_retries is not None and max_retries != prepared["max_retries"]:
        mismatch(f"max_retries must be {prepared['max_retries']}")
    if idempotency_key is not None and idempotency_key != prepared["idempotency_key"]:
        mismatch("idempotency_key is not the prepared key")
    if skills is not None and list(skills) != list(prepared["skills"]):
        mismatch("skills are not the prepared skills")
    if model_override is not None and model_override != prepared["model"]:
        mismatch("model is not the prepared model")
    if max_runtime_seconds is not None and max_runtime_seconds != prepared["max_runtime_seconds"]:
        mismatch("max_runtime_seconds is not the prepared runtime cap")
    if goal_mode or triage:
        mismatch("goal_mode and triage are not part of a checked commission")
    creator = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    try:
        run_id = int(os.environ["HERMES_KANBAN_RUN_ID"])
    except (KeyError, ValueError):
        run_id = None
    admission = {
        "version": 1, "creator_task_id": creator, "creator_run_id": run_id,
        "child": prepared["child"], "acceptance_standard": prepared["accept"],
        "evidence_requirement": prepared["evidence"], "retry_limit": prepared["max_retries"],
        "idempotency_key": prepared["idempotency_key"], "title": prepared["title"],
        "body_sha256": hashlib.sha256((prepared["body"] or "").encode()).hexdigest(),
    }
    return dict(admission=admission, title=prepared["title"], body=prepared["body"],
                assignee=prepared["assignee"], parents=list(prepared["parents"]),
                priority=prepared["priority"], max_retries=prepared["max_retries"],
                skills=list(prepared["skills"]), model_override=prepared["model"],
                provider_override=prepared["provider"],
                max_runtime_seconds=prepared["max_runtime_seconds"],
                idempotency_key=prepared["idempotency_key"])


def _replay(conn, task_id: str, request: Mapping[str, Any], title: str, creator: str,
            max_retries: Optional[int]) -> str:
    from hermes_cli.kanban_db import get_task_admission

    admission = get_task_admission(conn, task_id)
    if not admission:
        raise _refuse(f"idempotency key is already bound to {task_id} without a commissioning "
                      "record; refusing to treat it as this commission")
    expected = {"creator_task_id": creator, "child": str(request["child"]).strip(),
                "acceptance_standard": str(request["accept"]).strip(),
                "evidence_requirement": str(request["evidence"]).strip(), "title": title}
    if any(admission.get(field) != value for field, value in expected.items()):
        raise _refuse(f"idempotency key is already bound to a different commission ({task_id}); "
                      "the stored standard was not changed")
    if max_retries is not None and admission.get("retry_limit") != max_retries:
        raise _refuse(f"idempotency key is already bound to a different retry limit ({task_id})")
    return task_id


def resolve_commissioning(
    conn, request: Mapping[str, Any], *, creator_task_id: Optional[str], title: str,
    body: Optional[str], assignee: Optional[str], parents: tuple[str, ...], priority: int,
    max_retries: Optional[int], idempotency_key: Optional[str], skills: Optional[list[str]],
    model_override: Optional[str], provider_override: Optional[str],
    max_runtime_seconds: Optional[int], goal_mode: bool, triage: bool,
) -> Any:
    """Verify a commissioning claim; return a bound record or an existing task id."""
    from agent.delegation_context import owned_kanban_task

    creator = owned_kanban_task()
    if not creator:
        raise _refuse("only the dispatcher-owned commissioner that currently holds its task "
                      "may commission")
    if creator_task_id is not None and creator_task_id != creator:
        raise _refuse("creator identity does not match the commissioning owner")
    values = _values(request)
    if idempotency_key:
        row = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' "
            "ORDER BY created_at DESC LIMIT 1", (idempotency_key,),
        ).fetchone()
        if row:
            return _replay(conn, row["id"], values, title.strip(), creator, max_retries)
    prepared = run_prepare(values)
    return _bind(prepared, title=title, body=body, assignee=str(assignee or ""),
                 parents=tuple(parents), priority=priority, max_retries=max_retries,
                 idempotency_key=idempotency_key, skills=skills, model_override=model_override,
                 provider_override=provider_override,
                 max_runtime_seconds=max_runtime_seconds, goal_mode=goal_mode, triage=triage)
