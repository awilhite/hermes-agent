"""Native create verifies and freezes a Move commission before any row exists."""
import hashlib
import json

import pytest

ACCEPT = "Return the two fixture observations and name their source file."
EVIDENCE = "Include both observation labels from the local review specimen."
CHILD = "Orchard survey"
TITLE_INPUT = "Scope the orchard survey"
CANONICAL_TITLE = f"5548 child: {CHILD}: {TITLE_INPUT}"
KEY = "move-child-" + hashlib.sha256((CHILD + TITLE_INPUT).encode()).hexdigest()[:16]
STUB = '''
import hashlib, json, sys
def _value(flag):
    return sys.argv[sys.argv.index(flag) + 1]
def main():
    if '--prepare' not in sys.argv:
        print(json.dumps({'ok': False, 'error': 'prepare required'})); raise SystemExit(2)
    child, title = _value('--child'), _value('--title')
    accept, evidence = _value('--accept'), _value('--evidence')
    if len(accept.strip()) < 40 or len(evidence.strip()) < 40:
        print(json.dumps({'ok': False, 'error': "'--accept' is too short; state the standard concretely"}))
        raise SystemExit(2)
    if child != 'Orchard survey':
        print(json.dumps({'ok': False, 'error': "'" + child + "' is not a child project"})); raise SystemExit(2)
    parents = [sys.argv[i + 1] for i, v in enumerate(sys.argv) if v == '--parent']
    priority = int(_value('--priority')) if '--priority' in sys.argv else 0
    print(json.dumps(dict(state='prepared-only', board='projects', child=child,
        title='5548 child: ' + child + ': ' + title.strip(), body='BRIEF: ' + accept.strip(),
        accept=accept.strip(), evidence=evidence.strip(), assignee='project',
        skills=['writing-to-austin'], model='deepseek-flash', provider='deepseek',
        max_runtime_seconds=2700, max_retries=1, priority=priority, parents=parents,
        idempotency_key='move-child-' + hashlib.sha256((child + title).encode()).hexdigest()[:16])))
'''


@pytest.fixture
def board(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli import kanban_commissioning as kc
    wrapper = tmp_path / "move_child_card.py"
    wrapper.write_text(STUB)
    monkeypatch.setattr(kc, "WRAPPER_PATH", wrapper)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb.init_db()
    with kbc.connect_closing() as conn:
        creator = kb.create_task(conn, title="commissioner", assignee="project")
        monkeypatch.setenv("HERMES_KANBAN_TASK", creator)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "7")
        yield conn, kb, kc, creator


def _args(accept=ACCEPT, title=CANONICAL_TITLE, key=KEY):
    return dict(title=title, assignee="project", commissioning=dict(
        child=CHILD, title=TITLE_INPUT, why="Offline specimen only", accept=accept,
        evidence=EVIDENCE), max_retries=1, idempotency_key=key)


def _counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("tasks", "task_events", "task_links", "task_runs")}


def _created(conn, tid):
    return next(json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='created'", (tid,)))


def test_valid_commission_freezes_standard_and_retry(board):
    from tools import kanban_tools as kt
    conn, kb, _kc, creator = board
    result = json.loads(kt._handle_create(_args()))
    assert result["ok"], result
    tid = result["task_id"]
    task = kb.get_task(conn, tid)
    assert task.max_retries == 1 and task.body == "BRIEF: " + ACCEPT
    assert task.title == CANONICAL_TITLE and task.status == "ready"
    admission = kb.get_task_admission(conn, tid)
    assert admission == {
        "version": 1, "creator_task_id": creator, "creator_run_id": 7, "child": CHILD,
        "acceptance_standard": ACCEPT, "evidence_requirement": EVIDENCE, "retry_limit": 1,
        "idempotency_key": KEY, "title": CANONICAL_TITLE,
        "body_sha256": hashlib.sha256(task.body.encode()).hexdigest()}
    assert _created(conn, tid)["admission"] == admission
    assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (tid,)).fetchone()[0] == 0
    assert not conn.execute("SELECT 1 FROM task_links WHERE child_id=?", (tid,)).fetchone()


def test_invalid_standard_is_refused_before_any_row(board):
    from tools import kanban_tools as kt
    conn, _kb, _kc, _creator = board
    before = _counts(conn)
    result = json.loads(kt._handle_create(_args(accept="Too short")))
    assert not result.get("ok") and "commissioning refused" in result.get("error", "")
    assert _counts(conn) == before


def test_body_is_not_the_standard_after_edit(board):
    from tools import kanban_tools as kt
    conn, kb, _kc, _creator = board
    tid = json.loads(kt._handle_create(_args()))["task_id"]
    frozen = kb.get_task_admission(conn, tid)
    assert kb.edit_task(conn, tid, body="tampered body") is True
    assert kb.get_task(conn, tid).body == "tampered body"
    assert kb.get_task_admission(conn, tid) == frozen


def test_identical_replay_returns_one_card(board):
    from tools import kanban_tools as kt
    conn, _kb, _kc, _creator = board
    first = json.loads(kt._handle_create(_args()))
    second = json.loads(kt._handle_create(_args()))
    assert first["ok"] and second["ok"] and first["task_id"] == second["task_id"]
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_mismatched_create_is_refused_before_any_row(board):
    from tools import kanban_tools as kt
    conn, _kb, _kc, _creator = board
    before = _counts(conn)
    result = json.loads(kt._handle_create(_args(title="5548 child: " + CHILD + ": other")))
    assert not result.get("ok") and "does not match" in result.get("error", "")
    assert _counts(conn) == before


def test_commission_needs_the_owned_dispatcher_worker(board, monkeypatch):
    from tools import kanban_tools as kt
    conn, _kb, _kc, _creator = board
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    before = _counts(conn)
    result = json.loads(kt._handle_create(_args()))
    assert not result.get("ok") and "dispatcher-owned commissioner" in result.get("error", "")
    assert _counts(conn) == before


def test_ordinary_create_keeps_current_semantics(board):
    from tools import kanban_tools as kt
    conn, kb, _kc, _creator = board
    result = json.loads(kt._handle_create(dict(title="ordinary", assignee="project")))
    assert result["ok"]
    assert kb.get_task_admission(conn, result["task_id"]) is None


def test_commission_without_max_retries_uses_the_prepared_limit(board):
    """A commission takes retry_limit from the prepared record, not the caller."""
    from tools import kanban_tools as kt
    conn, kb, _kc, _creator = board
    args = _args()
    del args["max_retries"]
    result = json.loads(kt._handle_create(args))
    assert result["ok"], result
    assert kb.get_task(conn, result["task_id"]).max_retries == 1
    assert kb.get_task_admission(conn, result["task_id"])["retry_limit"] == 1
