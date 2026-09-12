# Exact-Packet Ready Authorization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a deliberate dashboard move to Ready authorize one exact Hermes work packet, and prevent a changed or unauthorized packet from opening a run or spawning a worker.

**Architecture:** Reuse Hermes's existing task row, append-only task events, per-board metadata, dashboard status transition, and transactional claim path. A focused domain module computes a canonical packet digest; current receipt fields make enforcement cheap, while authorization and revocation events preserve provenance. The feature is opt-in per board so existing boards retain their current behavior.

**Tech Stack:** Python, SQLite, Pydantic/FastAPI dashboard API, pytest, Ruff, generated dashboard JavaScript.

## Global Constraints

- `ready_authorization_required` defaults to `false`; non-opted-in boards and API clients remain behaviorally unchanged.
- Only an authenticated interactive dashboard request that deliberately moves a task to `ready` can mint authorization.
- The existing Ready move remains the only approval gesture; do not add a lane, comment, parent card, watcher, or external authorization service.
- The canonical packet binds title, body, assignee, routing, required skills, execution controls, direct parents, and a byte-verified attachment manifest.
- Priority, scheduling timestamps, comments, events, results, and run history do not affect authorization.
- A bound mutation atomically revokes the receipt; a Ready task returns to Todo with `Needs re-approval: work packet changed`.
- Claim recomputes the packet inside the claim transaction before `ready -> running`; failure creates no run and no worker process.
- Imports never revive authority; an opted-in imported board requires a fresh dashboard Ready action.
- Do not push, merge, install, restart Hermes, enable unattended pull, or change live boards while implementing this plan.

## File map

- Create `hermes_cli/kanban_ready_authorization.py`: canonical packet construction, attachment hashing, receipt comparison, and typed failure reasons.
- Modify `hermes_cli/kanban_db.py`: additive task migration, authorization/revocation transaction helpers, mutation hooks, event evidence, and claim enforcement.
- Modify `hermes_cli/kanban_db_workspace.py`: revoke on project/workspace routing changes.
- Modify `hermes_cli/kanban_db_connect.py`: invalidate imported receipts and preserve portable event history.
- Modify `hermes_cli/kanban_db_dispatch.py`: resolve the exact board and pass it to claim.
- Modify `hermes_cli/kanban.py`: pass CLI board scope through claim without granting CLI authorization power.
- Modify `plugins/kanban/dashboard/plugin_api.py`: expose the board flag, mint only from the owner dashboard transition, and return actionable rejection state.
- Modify `plugins/kanban/dashboard/dist/index.js`: render board configuration and the re-approval reason using existing generated bundle conventions.
- Modify `plugins/kanban/dashboard/dist/style.css`: style the compact re-approval message if existing classes are insufficient.
- Modify `tests/plugins/test_kanban_dashboard_plugin.py`: dashboard authorization, revocation, compatibility, and UI/API behavior.
- Create `tests/hermes_cli/test_kanban_ready_authorization.py`: canonicalization, bound-field coverage, attachment integrity, claims, concurrency, and import tests.
- Create `docs/kanban/ready-authorization.md`: opt-in behavior, exact-packet semantics, provenance, invalidation, import, and compatibility.

---

### Task 1: Canonical work-packet domain and additive storage

**Files:**
- Create: `hermes_cli/kanban_ready_authorization.py`
- Modify: `hermes_cli/kanban_db.py`
- Create: `tests/hermes_cli/test_kanban_ready_authorization.py`

**Interfaces:**
- Produces: `PacketDigestResult(digest: str | None, reason: str | None)`, `compute_ready_packet_digest(conn: sqlite3.Connection, task_id: str) -> PacketDigestResult`, and nullable task columns `ready_authorization_digest`, `ready_authorized_at`, `ready_authorized_by`, `ready_authorization_source`, `ready_authorization_event_id`.
- Consumes: existing task, dependency, attachment, and task-event tables from `KanbanDB`.

- [ ] **Step 1: Write failing migration and digest tests**

```python
def test_ready_authorization_columns_are_additive(db):
    columns = {row[1] for row in db.conn.execute("PRAGMA table_info(tasks)")}
    assert {
        "ready_authorization_digest",
        "ready_authorized_at",
        "ready_authorized_by",
        "ready_authorization_source",
        "ready_authorization_event_id",
    } <= columns


def test_packet_digest_is_stable_across_parent_and_attachment_order(db, tmp_path):
    task_id = make_task_with_two_parents_and_two_attachments(db, tmp_path)
    first = compute_ready_packet_digest(db.conn, task_id)
    reverse_dependency_and_attachment_row_order(db, task_id)
    second = compute_ready_packet_digest(db.conn, task_id)
    assert first.reason is None
    assert second.reason is None
    assert first.digest == second.digest


def test_packet_digest_fails_closed_when_attachment_bytes_are_missing(db, tmp_path):
    task_id, attachment_path = make_task_with_attachment(db, tmp_path)
    attachment_path.unlink()
    result = compute_ready_packet_digest(db.conn, task_id)
    assert result.digest is None
    assert result.reason == "attachment_unreadable"
```

- [ ] **Step 2: Run the focused tests and confirm failure**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py -k 'columns or digest'`

Expected: failures because the columns and domain module do not exist.

- [ ] **Step 3: Add the migration and focused domain module**

Use a frozen result type and canonical JSON bytes:

```python
@dataclass(frozen=True)
class PacketDigestResult:
    digest: str | None
    reason: str | None = None


def _canonical_json(value: dict[str, object]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def compute_ready_packet_digest(
    conn: sqlite3.Connection, task_id: str
) -> PacketDigestResult:
    packet = _load_canonical_packet(conn, task_id)
    if isinstance(packet, PacketDigestResult):
        return packet
    return PacketDigestResult(hashlib.sha256(_canonical_json(packet)).hexdigest())
```

Build the packet with explicit keys and `None` values. Sort parent IDs lexically. For each attachment, hash the stored file bytes in chunks and sort the manifest by attachment ID. Return `task_not_found`, `attachment_unreadable`, or `attachment_size_mismatch` rather than producing a partial digest.

- [ ] **Step 4: Run the domain tests**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py -k 'columns or digest'`

Expected: all selected tests pass.

- [ ] **Step 5: Commit the domain unit**

```bash
git add hermes_cli/kanban_ready_authorization.py hermes_cli/kanban_db.py tests/hermes_cli/test_kanban_ready_authorization.py
git commit -m "feat: define ready authorization packet"
```

### Task 2: Supported per-board policy and dashboard principal

**Files:**
- Modify: `plugins/kanban/dashboard/plugin_api.py`
- Modify: `tests/plugins/test_kanban_dashboard_plugin.py`

**Interfaces:**
- Consumes: `compute_ready_packet_digest(conn, task_id)` from Task 1 and existing `board.json` load/save helpers.
- Produces: board metadata field `ready_authorization_required: bool`, API update field of the same name, and `DashboardPrincipal(actor: str, source: str, can_authorize_ready: bool)` resolved from the request authentication context.

- [ ] **Step 1: Write failing policy and principal tests**

```python
def test_existing_board_defaults_ready_authorization_off(client, board):
    response = client.get(f"/api/boards/{board.id}")
    assert response.status_code == 200
    assert response.json()["ready_authorization_required"] is False


def test_board_policy_round_trips_through_supported_api(client, board):
    response = client.patch(
        f"/api/boards/{board.id}",
        json={"ready_authorization_required": True},
    )
    assert response.status_code == 200
    assert response.json()["ready_authorization_required"] is True


def test_service_token_cannot_mint_ready_authorization(service_client, opted_in_board, task):
    response = service_client.patch(
        f"/api/tasks/{task.id}", json={"status": "ready"}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "interactive_authorization_required"
```

- [ ] **Step 2: Run the tests and confirm failure**

Run: `pytest -q tests/plugins/test_kanban_dashboard_plugin.py -k 'authorization_off or policy_round_trips or service_token'`

Expected: failures because the board field and principal capability are absent.

- [ ] **Step 3: Extend existing board models and authentication mapping**

Add `ready_authorization_required: bool = False` to the existing board response/update models. Persist it in `board.json` using the same atomic write path as other board properties. Resolve authorization provenance as follows:

```python
@dataclass(frozen=True)
class DashboardPrincipal:
    actor: str
    source: str
    can_authorize_ready: bool


def ready_authorization_principal(request: Request) -> DashboardPrincipal:
    if verified_user := request.scope.get("verified_user"):
        return DashboardPrincipal(
            actor=str(verified_user["id"]),
            source=str(verified_user["provider"]),
            can_authorize_ready=True,
        )
    if request.scope.get("owner_loopback_session") is True:
        return DashboardPrincipal(
            actor="local-dashboard-owner",
            source="owner-loopback-session",
            can_authorize_ready=True,
        )
    return DashboardPrincipal("service-token", "service-token", False)
```

Adapt the exact scope keys to the existing authentication middleware; preserve the semantic labels above and never describe an unverified loopback request as a named human.

- [ ] **Step 4: Run policy and principal tests**

Run: `pytest -q tests/plugins/test_kanban_dashboard_plugin.py -k 'authorization_off or policy_round_trips or service_token'`

Expected: all selected tests pass.

- [ ] **Step 5: Commit the board-policy unit**

```bash
git add plugins/kanban/dashboard/plugin_api.py tests/plugins/test_kanban_dashboard_plugin.py
git commit -m "feat: add board ready authorization policy"
```

### Task 3: Atomic dashboard Ready authorization

**Files:**
- Modify: `hermes_cli/kanban_db.py`
- Modify: `plugins/kanban/dashboard/plugin_api.py`
- Modify: `tests/plugins/test_kanban_dashboard_plugin.py`
- Modify: `tests/hermes_cli/test_kanban_ready_authorization.py`

**Interfaces:**
- Consumes: `DashboardPrincipal` and `compute_ready_packet_digest` from Tasks 1-2.
- Produces: `KanbanDB.authorize_ready(task_id: str, actor: str, source: str) -> dict[str, object]`, which writes status, receipt fields, and a `ready_authorized` event in one transaction.

- [ ] **Step 1: Write failing atomicity tests**

```python
def test_dashboard_ready_writes_status_receipt_and_event(client, opted_in_board, task):
    response = client.patch(f"/api/tasks/{task.id}", json={"status": "ready"})
    assert response.status_code == 200
    stored = load_task(task.id)
    event = latest_event(task.id, "ready_authorized")
    assert stored["status"] == "ready"
    assert stored["ready_authorization_digest"] == event["data"]["digest"]
    assert stored["ready_authorization_event_id"] == event["id"]


def test_digest_failure_rolls_back_ready_move(client, opted_in_board, task_with_missing_file):
    before = load_task(task_with_missing_file.id)
    response = client.patch(
        f"/api/tasks/{task_with_missing_file.id}", json={"status": "ready"}
    )
    after = load_task(task_with_missing_file.id)
    assert response.status_code == 409
    assert after["status"] == before["status"]
    assert after["ready_authorization_digest"] is None
    assert count_events(task_with_missing_file.id, "ready_authorized") == 0
```

- [ ] **Step 2: Run the focused tests and confirm failure**

Run: `pytest -q tests/plugins/test_kanban_dashboard_plugin.py tests/hermes_cli/test_kanban_ready_authorization.py -k 'writes_status_receipt or rolls_back_ready'`

Expected: failures because Ready currently changes status without a receipt.

- [ ] **Step 3: Implement the single transaction**

Inside `authorize_ready`, begin the same immediate write transaction used by claim, calculate the digest using that connection, insert `ready_authorized`, update the five receipt fields plus `status='ready'`, and commit. Return a structured conflict on any digest failure. Route only deliberate opted-in dashboard Ready transitions through this method; all other task patches keep their existing behavior except that they cannot mint receipt fields.

The event data must be exact:

```python
{
    "digest": digest,
    "actor": actor,
    "source": source,
    "authorized_at": authorized_at,
}
```

- [ ] **Step 4: Run the atomicity tests**

Run: `pytest -q tests/plugins/test_kanban_dashboard_plugin.py tests/hermes_cli/test_kanban_ready_authorization.py -k 'writes_status_receipt or rolls_back_ready'`

Expected: all selected tests pass.

- [ ] **Step 5: Commit the authorization unit**

```bash
git add hermes_cli/kanban_db.py plugins/kanban/dashboard/plugin_api.py tests/plugins/test_kanban_dashboard_plugin.py tests/hermes_cli/test_kanban_ready_authorization.py
git commit -m "feat: authorize exact packet on ready move"
```

### Task 4: Complete revocation coverage for supported mutations

**Files:**
- Modify: `hermes_cli/kanban_db.py`
- Modify: `hermes_cli/kanban_db_workspace.py`
- Modify: `plugins/kanban/dashboard/plugin_api.py`
- Modify: `tests/hermes_cli/test_kanban_ready_authorization.py`

**Interfaces:**
- Consumes: receipt columns from Task 1.
- Produces: `KanbanDB.revoke_ready_authorization(task_id: str, changed_fields: Collection[str], reason: str = "work_packet_changed") -> bool` and shared constant `READY_AUTH_BOUND_FIELDS: frozenset[str]`.

- [ ] **Step 1: Add a parameterized failing mutation matrix**

```python
@pytest.mark.parametrize(
    "mutation",
    [
        "title", "body", "assignee", "tenant", "project", "workspace",
        "required_skills", "model", "provider", "reasoning_effort",
        "runtime", "retry", "goal_loop", "workflow", "completion_contract",
        "parent_link", "parent_unlink", "attachment_add", "attachment_remove",
        "attachment_replace",
    ],
)
def test_bound_mutation_revokes_and_returns_ready_task_to_todo(authorized_task, mutation):
    apply_supported_mutation(authorized_task, mutation)
    stored = load_task(authorized_task.id)
    assert stored["status"] == "todo"
    assert stored["ready_authorization_digest"] is None
    event = latest_event(authorized_task.id, "authorization_revoked")
    assert mutation_matches_event(mutation, event)


@pytest.mark.parametrize("mutation", ["priority", "schedule", "comment"])
def test_unbound_mutation_preserves_authorization(authorized_task, mutation):
    digest = load_task(authorized_task.id)["ready_authorization_digest"]
    apply_supported_mutation(authorized_task, mutation)
    assert load_task(authorized_task.id)["ready_authorization_digest"] == digest
```

- [ ] **Step 2: Run the mutation matrix and confirm failure**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py -k 'mutation'`

Expected: bound paths fail until all supported mutations invoke shared revocation.

- [ ] **Step 3: Implement one revocation helper and wire every supported path**

The helper must execute inside the caller's transaction, clear every current-receipt field, append one `authorization_revoked` event containing sorted `changed_fields`, prior digest, prior authorization event ID, and reason, and change `ready` to `todo`. It returns `False` without writing an event when no receipt exists. Route task edits, assignment and execution override setters, link/unlink, attachment add/update/delete, and workspace/project routing through the helper. Keep priority, scheduling, and ordinary comments outside the bound set.

- [ ] **Step 4: Run mutation and existing affected tests**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py -k 'mutation or attachment or link or override or workspace'`

Expected: all selected tests pass and existing mutation behavior remains intact.

- [ ] **Step 5: Commit revocation coverage**

```bash
git add hermes_cli/kanban_db.py hermes_cli/kanban_db_workspace.py plugins/kanban/dashboard/plugin_api.py tests/hermes_cli/test_kanban_ready_authorization.py
git commit -m "feat: revoke changed ready packets"
```

### Task 5: Claim-time enforcement before run creation and worker spawn

**Files:**
- Modify: `hermes_cli/kanban_db.py`
- Modify: `hermes_cli/kanban_db_dispatch.py`
- Modify: `hermes_cli/kanban.py`
- Modify: `tests/hermes_cli/test_kanban_ready_authorization.py`

**Interfaces:**
- Consumes: exact `board_id`/board directory, board policy, current receipt, and `compute_ready_packet_digest`.
- Produces: `claim_task(task_id: str, *, board_id: str | None = None, ...)` enforcement result codes `authorization_required`, `authorization_stale`, and `authorization_unverifiable`; accepted claim event fields `ready_authorization_digest` and `ready_authorization_event_id`.

- [ ] **Step 1: Write failing claim, tamper, compatibility, and concurrency tests**

```python
@pytest.mark.parametrize(
    ("receipt_state", "expected_code"),
    [
        ("missing", "authorization_required"),
        ("stale_body", "authorization_stale"),
        ("tampered_attachment", "authorization_stale"),
        ("unreadable_attachment", "authorization_unverifiable"),
    ],
)
def test_opted_in_claim_rejects_before_run(ready_task, receipt_state, expected_code):
    arrange_receipt_state(ready_task, receipt_state)
    result = claim(ready_task)
    assert result.code == expected_code
    assert count_runs(ready_task.id) == 0
    assert load_task(ready_task.id)["status"] == "todo"


def test_legacy_board_claim_is_unchanged(legacy_ready_task):
    result = claim(legacy_ready_task)
    assert result.claimed is True
    assert count_runs(legacy_ready_task.id) == 1


def test_two_claimers_create_one_run_and_one_claim_event(authorized_task):
    results = concurrently_claim_twice(authorized_task)
    assert sum(result.claimed for result in results) == 1
    assert count_runs(authorized_task.id) == 1
    assert count_events(authorized_task.id, "claimed") == 1
```

- [ ] **Step 2: Run claim tests and confirm failure**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py -k 'claim or two_claimers or legacy_board'`

Expected: authorization-specific cases fail while the legacy control passes.

- [ ] **Step 3: Enforce policy in the existing claim transaction**

Resolve the exact board before opening the transaction. For opted-in boards, after `BEGIN IMMEDIATE` and before run insertion or `ready -> running`, require a receipt, recompute the packet, and compare with `hmac.compare_digest`. On failure, clear receipt fields, move the task to Todo, append `claim_rejected` with the typed code plus stored and observed digests where available, commit, and return without creating a run. On success, include the receipt digest and event ID in the claim event and continue through the existing compare-and-set.

Update both dispatcher and CLI callers to pass their already-resolved board identity. A missing board identity must never guess an opted-in policy; use existing scoped-board resolution or return an explicit ambiguity error.

- [ ] **Step 4: Prove worker launch is downstream of accepted claim**

Add a dispatcher test with a spy launcher:

```python
def test_rejected_authorization_never_invokes_worker_launcher(dispatcher, stale_task, spy_launcher):
    dispatcher.dispatch_once(stale_task.id)
    spy_launcher.assert_not_called()
    assert count_runs(stale_task.id) == 0
```

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py -k 'claim or launcher or two_claimers or legacy_board'`

Expected: all selected tests pass.

- [ ] **Step 5: Commit enforcement**

```bash
git add hermes_cli/kanban_db.py hermes_cli/kanban_db_dispatch.py hermes_cli/kanban.py tests/hermes_cli/test_kanban_ready_authorization.py
git commit -m "feat: enforce ready receipt before claim"
```

### Task 6: Import invalidation and visible operator feedback

**Files:**
- Modify: `hermes_cli/kanban_db_connect.py`
- Modify: `plugins/kanban/dashboard/plugin_api.py`
- Modify: `plugins/kanban/dashboard/dist/index.js`
- Modify: `plugins/kanban/dashboard/dist/style.css`
- Modify: `tests/hermes_cli/test_kanban_ready_authorization.py`
- Modify: `tests/plugins/test_kanban_dashboard_plugin.py`

**Interfaces:**
- Consumes: board policy and revocation helper.
- Produces: imported opted-in tasks with no live receipt, preserved historical events, and API/UI field `authorization_notice: str | None` containing `Needs re-approval: work packet changed` after revocation or stale claim.

- [ ] **Step 1: Write failing import and response tests**

```python
def test_import_preserves_history_but_clears_live_receipt(exported_authorized_board):
    imported = import_board(exported_authorized_board)
    task = imported.task()
    assert task.ready_authorization_digest is None
    assert task.status == "todo"
    assert imported.count_events(task.id, "ready_authorized") == 1
    assert imported.latest_event(task.id, "authorization_revoked")["data"]["reason"] == "import_requires_reauthorization"


def test_revoked_task_response_contains_reapproval_notice(client, revoked_task):
    response = client.get(f"/api/tasks/{revoked_task.id}")
    assert response.json()["authorization_notice"] == "Needs re-approval: work packet changed"
```

- [ ] **Step 2: Run import and response tests and confirm failure**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py -k 'import_preserves or reapproval_notice'`

Expected: failures because import currently preserves live state and the response omits the notice.

- [ ] **Step 3: Invalidate imported authority and expose notice state**

After the native import has loaded rows and events, inspect the destination board policy. On opted-in boards, clear live receipt fields for every imported task. If a task had a receipt or is Ready, move it to Todo and append one `authorization_revoked` event with reason `import_requires_reauthorization`; retain the imported `ready_authorized` history. Derive `authorization_notice` from the latest relevant revocation/rejection event rather than adding an editable task field.

- [ ] **Step 4: Render the compact notice in the existing card detail surface**

In the generated dashboard bundle, add a small warning row only when `authorization_notice` is non-null. Use the exact copy from the API and the existing warning color/token. Add no modal, lane, checkbox, or secondary approval control. Extend the current static bundle assertion to require both the response field and rendered copy.

- [ ] **Step 5: Run import, API, and dashboard tests**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py -k 'import or authorization_notice or reapproval'`

Expected: all selected tests pass.

- [ ] **Step 6: Commit recovery and feedback behavior**

```bash
git add hermes_cli/kanban_db_connect.py plugins/kanban/dashboard/plugin_api.py plugins/kanban/dashboard/dist/index.js plugins/kanban/dashboard/dist/style.css tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py
git commit -m "feat: require reapproval after packet invalidation"
```

### Task 7: Regression proof, documentation, and upstream review packet

**Files:**
- Create: `docs/kanban/ready-authorization.md`
- Review: every file changed in Tasks 1-6.

**Interfaces:**
- Consumes: completed feature and test suite.
- Produces: reviewer-ready local branch with documented policy, migration behavior, security boundary, verification evidence, and no deployment side effects.

- [ ] **Step 1: Document the operator contract**

Add a section titled `Exact-packet Ready authorization` with these facts: disabled by default; dashboard Ready is the single approval gesture; bound changes return the task to Todo; priority and comments do not revoke; imports require a fresh Ready action; service/CLI callers cannot mint authority; claim rejects before a run or worker exists; disabling the flag preserves history but stops enforcement.

- [ ] **Step 2: Run focused tests**

Run: `pytest -q tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py`

Expected: all tests pass.

- [ ] **Step 3: Run the affected regression set**

Run: `pytest -q tests/plugins/test_kanban_dashboard_plugin.py tests/hermes_cli/test_kanban_ready_authorization.py tests/hermes_cli/test_kanban_db.py tests/hermes_cli/test_kanban_dispatch_lock.py tests/hermes_cli/test_kanban_dispatch_tick_hook.py tests/hermes_cli/test_kanban_cli.py tests/hermes_cli/test_kanban_cli_dispatch_passthrough.py tests/plugins/test_kanban_attachments.py tests/plugins/test_kanban_board_lifecycle_api.py`

Expected: all selected tests pass, with only already-documented skips.

- [ ] **Step 4: Run static checks and inspect the patch**

```bash
ruff check hermes_cli/kanban_ready_authorization.py hermes_cli/kanban_db.py hermes_cli/kanban_db_workspace.py hermes_cli/kanban_db_connect.py hermes_cli/kanban_db_dispatch.py hermes_cli/kanban.py plugins/kanban/dashboard/plugin_api.py tests/hermes_cli/test_kanban_ready_authorization.py tests/plugins/test_kanban_dashboard_plugin.py
node -c plugins/kanban/dashboard/dist/index.js
git diff --check
git status --short
```

Expected: no Ruff findings, valid JavaScript syntax, no whitespace errors, and only intended files changed.

- [ ] **Step 5: Perform the security and compatibility review**

Confirm directly from the diff and tests that: untrusted callers cannot mint receipts; loopback provenance does not claim a verified person; attachment content is rehashed at claim; digest comparison is constant-time; missing board policy fails explicitly; rejected claims create neither run nor worker; mutation and receipt writes share transactions; non-opted-in paths are unchanged; imports cannot revive authority; and receipt/event data contains no attachment contents or secrets.

- [ ] **Step 6: Commit documentation and final verification adjustments**

```bash
git add docs/kanban/ready-authorization.md
git commit -m "docs: explain exact-packet ready authorization"
```

Stage only paths actually changed. If no documentation correction is needed after Step 1's commit grouping, do not create an empty commit.

- [ ] **Step 7: Prepare—but do not publish—the upstream review summary**

Record in the local branch description or a scratch review note: the user problem, why an event watcher is insufficient, the opt-in compatibility boundary, schema changes, exact digest inclusions/exclusions, authorization provenance, revocation matrix, claim ordering, import behavior, test commands and results, and screenshots of normal Ready plus re-approval feedback. Stop with the branch local; pushing and opening an upstream pull request require separate authorization.

## Completion criteria

- The opted-in dashboard Ready transition atomically writes Ready state, receipt, and immutable authorization evidence.
- Every supported bound mutation revokes authorization in the same transaction; priority, scheduling, and comments do not.
- Missing, stale, tampered, or unverifiable packets are rejected before run creation and worker launch.
- Accepted claim evidence points to the exact authorization digest and event.
- Imported authority is invalidated while historical events survive.
- Existing boards remain unchanged unless explicitly opted in.
- The UI preserves a single approval gesture and displays an actionable re-approval reason.
- Focused tests, affected regressions, Ruff, JavaScript syntax, and `git diff --check` pass.
- The result remains a local review branch with no push, merge, installation, runtime restart, or unattended execution.
