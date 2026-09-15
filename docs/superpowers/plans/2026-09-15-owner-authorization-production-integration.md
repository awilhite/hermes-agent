# Owner-Authorization Production Integration Plan

**Goal:** Let a trusted vault-aware controller release an exact Hermes work
packet only when its owning project is active, while Hermes enforces the local
receipt before claim and ordinary boards remain unchanged.

## Boundaries

- Hermes owns generic receipt storage, validation, revocation, import safety,
  board policy, claim enforcement, and operator-visible rejection reasons.
- Austin's controller owns reading vault frontmatter and translating
  `type: project` plus `status: active` into a project-owner receipt.
- The generic receipt accepts standing-system provenance, but standing-system
  issuance remains with the separately designed orchestration backbone; this
  tranche does not invent that event ledger.
- No installation, live board/card mutation, scheduling, migration, push, or
  unattended execution.

## Implementation sequence

1. **Generic receipt domain and migration**
   - Add a topical `kanban_owner_authorization.py` module with a typed receipt,
     canonical JSON, validation, and stable rejection reasons.
   - Add one nullable receipt column through both fresh schema and the existing
     additive migration path.
   - Write failing tests first for valid project/standing-system receipts,
     missing fields, digest mismatch, expiry, revocation, and invalid decisions.

2. **Atomic authorization and claim enforcement**
   - Extend the existing exact-packet transaction to persist owner provenance
     and bind it to the packet digest.
   - Make owner policy imply exact-packet policy; reject missing, stale,
     inactive, expired, or revoked authority before opening a run.
   - Clear owner authority on every packet revocation and policy reset.
   - Write failing claim/dispatcher tests first, including unchanged legacy
     behavior.

3. **Supported controller surface and operator feedback**
   - Add an explicit controller-only Kanban release command that accepts a
     receipt JSON file, atomically authorizes the card, and reports structured
     errors. Ordinary CLI status changes still cannot mint authorization.
   - Expose the owner-policy field through board create/update APIs and include
     actionable authorization rejection state in task responses.
   - Preserve board metadata and invalidate live receipts across export/import.
   - Write parser, CLI, API, and transfer tests before each behavior.

4. **Vault-aware project release controller**
   - Add a small portable script in `agent-home/bin` that confines owner-note
     resolution to an explicit vault root, parses current frontmatter, requires
     `type: project` and `status: active`, constructs the generic receipt, and
     invokes the supported Hermes release command with a temporary receipt file.
   - Fail closed on missing/malformed/stale authority and emit machine-readable
     evidence. Add standard-library unit tests before implementation.

5. **Verification and operability evidence**
   - Run focused red/green tests, the affected canonical Hermes regression set,
     Ruff, diff integrity, and controller tests.
   - Exercise one end-to-end synthetic vault + isolated board flow: active
     project releases; parked project does not; altered packet does not claim;
     ordinary board remains unchanged.
   - Record recovery/alert/fix behavior for vault unavailable, malformed owner,
     expired/revoked receipt, Hermes unavailable, and schema/version mismatch.

## Stop point

Stop after verified local commits in the isolated Hermes branch and agent-home.
Do not install either component or create the Projects board. Those require the
next explicit gate.
