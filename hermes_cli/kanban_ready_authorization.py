"""Canonical work-packet hashing for exact-packet Ready authorization."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PacketDigestResult:
    """A digest or the stable reason the packet could not be verified."""

    digest: str | None
    reason: str | None = None


_TASK_PACKET_COLUMNS = (
    "title",
    "body",
    "assignee",
    "tenant",
    "project_id",
    "workspace_kind",
    "workspace_path",
    "branch_name",
    "skills",
    "model_override",
    "provider_override",
    "reasoning_effort",
    "max_runtime_seconds",
    "max_retries",
    "goal_mode",
    "goal_max_turns",
    "workflow_template_id",
    "current_step_key",
    "completion_contract",
)


def _canonical_json(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _attachment_digest(path: Path, declared_size: int) -> PacketDigestResult:
    try:
        digest = hashlib.sha256()
        bytes_read = 0
        with path.open("rb") as handle:
            before = os.fstat(handle.fileno())
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
                bytes_read += len(chunk)
            after = os.fstat(handle.fileno())
    except OSError:
        return PacketDigestResult(None, "attachment_unreadable")

    if bytes_read != declared_size:
        return PacketDigestResult(None, "attachment_size_mismatch")
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return PacketDigestResult(None, "attachment_changed_during_read")
    return PacketDigestResult(digest.hexdigest())


def _decode_json_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, list):
        return None
    return [str(item) for item in parsed]


def compute_ready_packet_digest(
    conn: sqlite3.Connection, task_id: str
) -> PacketDigestResult:
    """Hash all execution-bearing task state, including stored attachment bytes."""

    columns = ", ".join(_TASK_PACKET_COLUMNS)
    task = conn.execute(
        f"SELECT {columns} FROM tasks WHERE id = ?",  # noqa: S608 - fixed column list
        (task_id,),
    ).fetchone()
    if task is None:
        return PacketDigestResult(None, "task_not_found")

    task_packet = {name: task[name] for name in _TASK_PACKET_COLUMNS}
    task_packet["skills"] = _decode_json_list(task_packet["skills"])
    task_packet["goal_mode"] = bool(task_packet["goal_mode"])

    parents = [
        row["parent_id"]
        for row in conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id",
            (task_id,),
        ).fetchall()
    ]

    attachments: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT id, filename, stored_path, content_type, size "
        "FROM task_attachments WHERE task_id = ? ORDER BY id",
        (task_id,),
    ).fetchall()
    for row in rows:
        declared_size = int(row["size"])
        byte_digest = _attachment_digest(Path(row["stored_path"]), declared_size)
        if byte_digest.digest is None:
            return byte_digest
        attachments.append(
            {
                "id": int(row["id"]),
                "filename": row["filename"],
                "content_type": row["content_type"],
                "declared_size": declared_size,
                "byte_sha256": byte_digest.digest,
            }
        )

    packet = {
        "task": task_packet,
        "direct_parent_ids": parents,
        "attachments": attachments,
    }
    return PacketDigestResult(hashlib.sha256(_canonical_json(packet)).hexdigest())
