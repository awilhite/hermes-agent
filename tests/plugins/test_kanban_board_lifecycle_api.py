"""Kanban dashboard plugin: board rename + delete over the REST surface.

The desktop board switcher drives both from its kebab menu and reads
``result.new_path`` back to tell the user where an archived board went, so
these assert the response shape as well as the on-disk outcome.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_plugin_lifecycle_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def client(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


def test_rename_board_keeps_slug(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget", "name": "Widget"})

    r = client.patch("/api/plugins/kanban/boards/widget", json={"name": "Gadget"})
    assert r.status_code == 200, r.text
    assert r.json()["board"] == {**r.json()["board"], "slug": "widget", "name": "Gadget"}

    listed = next(b for b in client.get("/api/plugins/kanban/boards").json()["boards"] if b["slug"] == "widget")
    assert listed["name"] == "Gadget"


def test_existing_board_defaults_ready_authorization_off(client):
    response = client.get("/api/plugins/kanban/boards")
    assert response.status_code == 200
    default = next(board for board in response.json()["boards"] if board["slug"] == "default")
    assert default["ready_authorization_required"] is False
    assert default["owner_authorization_required"] is False


def test_board_ready_authorization_policy_round_trips(client):
    created = client.post(
        "/api/plugins/kanban/boards",
        json={"slug": "controlled", "ready_authorization_required": True},
    )
    assert created.status_code == 200, created.text
    assert created.json()["board"]["ready_authorization_required"] is True

    disabled = client.patch(
        "/api/plugins/kanban/boards/controlled",
        json={"ready_authorization_required": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["board"]["ready_authorization_required"] is False
    assert kb.read_board_metadata("controlled")["ready_authorization_required"] is False


def test_board_owner_authorization_policy_round_trips_and_holds_ready_tasks(client):
    created = client.post(
        "/api/plugins/kanban/boards",
        json={"slug": "owned", "owner_authorization_required": False},
    )
    assert created.status_code == 200, created.text
    task = client.post(
        "/api/plugins/kanban/tasks?board=owned",
        json={"title": "Existing ready task", "assignee": "worker"},
    ).json()["task"]

    enabled = client.patch(
        "/api/plugins/kanban/boards/owned",
        json={"owner_authorization_required": True},
    )

    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["board"]["owner_authorization_required"] is True
    with kbc.connect_closing(board="owned") as conn:
        held = conn.execute(
            "SELECT status, ready_authorization_needed FROM tasks WHERE id = ?", (task["id"],),
        ).fetchone()
    assert tuple(held) == ("todo", 1)

    disabled = client.patch(
        "/api/plugins/kanban/boards/owned",
        json={"owner_authorization_required": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["board"]["owner_authorization_required"] is False


def test_dashboard_ready_cannot_bypass_owner_controller(client):
    client.post(
        "/api/plugins/kanban/boards",
        json={"slug": "owned", "owner_authorization_required": True},
    )
    task = client.post(
        "/api/plugins/kanban/tasks?board=owned",
        json={"title": "Controller only", "assignee": "worker"},
    ).json()["task"]
    client.patch(
        f"/api/plugins/kanban/tasks/{task['id']}?board=owned",
        json={"status": "todo"},
    )

    response = client.patch(
        f"/api/plugins/kanban/tasks/{task['id']}?board=owned",
        json={"status": "ready"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "owner_authorization_required"


def test_policy_toggle_never_revives_old_authority_and_releases_disabled_hold(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "toggle"})
    task = client.post(
        "/api/plugins/kanban/tasks?board=toggle",
        json={"title": "Existing ready task", "assignee": "worker"},
    ).json()["task"]

    enabled = client.patch(
        "/api/plugins/kanban/boards/toggle",
        json={"ready_authorization_required": True},
    )
    assert enabled.status_code == 200, enabled.text
    with kbc.connect_closing(board="toggle") as conn:
        held = conn.execute(
            "SELECT status, ready_authorization_digest, ready_authorization_needed "
            "FROM tasks WHERE id = ?", (task["id"],),
        ).fetchone()
    assert tuple(held) == ("todo", None, 1)

    disabled = client.patch(
        "/api/plugins/kanban/boards/toggle",
        json={"ready_authorization_required": False},
    )
    assert disabled.status_code == 200, disabled.text
    with kbc.connect_closing(board="toggle") as conn:
        released = conn.execute(
            "SELECT status, ready_authorization_digest, ready_authorization_needed "
            "FROM tasks WHERE id = ?", (task["id"],),
        ).fetchone()
    assert tuple(released) == ("ready", None, 0)

    reenabled = client.patch(
        "/api/plugins/kanban/boards/toggle",
        json={"ready_authorization_required": True},
    )
    assert reenabled.status_code == 200, reenabled.text
    with kbc.connect_closing(board="toggle") as conn:
        held_again = conn.execute(
            "SELECT status, ready_authorization_digest, ready_authorization_needed "
            "FROM tasks WHERE id = ?", (task["id"],),
        ).fetchone()
    assert tuple(held_again) == ("todo", None, 1)


def test_delete_board_archives_and_reverts_current(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget", "name": "Widget"})
    client.post("/api/plugins/kanban/tasks?board=widget", json={"title": "do the thing"})
    kb.set_current_board("widget")

    r = client.delete("/api/plugins/kanban/boards/widget")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["result"]["action"] == "archived"
    assert body["current"] == "default"

    # The switcher shows this path, so it must point at real recoverable data.
    archived = Path(body["result"]["new_path"])
    assert archived.is_dir()
    assert (archived / "kanban.db").exists()
    assert not kb.board_dir("widget").exists()

    assert all(b["slug"] != "widget" for b in client.get("/api/plugins/kanban/boards").json()["boards"])


def test_delete_board_hard_leaves_nothing(client):
    client.post("/api/plugins/kanban/boards", json={"slug": "widget"})

    r = client.delete("/api/plugins/kanban/boards/widget?delete=true")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["action"] == "deleted"
    assert not kb.board_dir("widget").exists()


def test_delete_default_board_is_refused(client):
    r = client.delete("/api/plugins/kanban/boards/default")
    assert r.status_code == 400
    assert "default" in r.json()["detail"]
