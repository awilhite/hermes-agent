# Exact-packet Ready authorization

Exact-packet Ready authorization is an opt-in board policy for queues where a
human must approve the precise work a worker will execute. It is disabled by
default, so existing boards keep their current behavior.

Enable **Require exact-packet approval for Ready** in the board settings. On an
enabled board, moving a card to Ready in the authenticated dashboard is the one
approval gesture. Hermes records who authorized it, when, and a digest of the
approved packet in the same transaction as the status change.

The approved packet includes:

- title and body;
- assignee and project/workspace routing;
- required skills, model, provider, and reasoning settings;
- runtime, retry, goal-loop, workflow, and completion-contract controls;
- direct dependencies; and
- attachment identity, metadata, declared size, and the SHA-256 digest of the
  stored bytes.

Priority, scheduling timestamps, comments, results, events, and run history are
not execution instructions and can change without revoking approval.

Changing a bound field through a supported Hermes interface clears the current
authorization in the same transaction. A Ready card returns to Todo and shows
**Needs re-approval: work packet changed**. Moving it to Ready again approves
the new packet. Claim also re-hashes the packet, so direct database or file
tampering is rejected even when it bypasses the normal mutation hooks.

Only an interactive dashboard identity can authorize Ready. A verified login is
recorded by provider and stable user ID. An owner-bound loopback dashboard is
recorded as `local-dashboard-owner`; Hermes does not claim to know which person
used it. Service tokens, CLI commands, imports, dependency recomputation, and
agent tools cannot mint authorization.

Claim verifies the receipt inside the existing SQLite write transaction before
the `ready -> running` update. A missing, stale, or unverifiable packet returns
the card to Todo, records a rejection event, and creates neither a run nor a
worker process. A successful claim event references the accepted packet digest
and authorization event.

Native export preserves receipt history. Import preserves that history but
clears live authority and requires a fresh Ready action. Disabling the board
policy clears authorization holds and resumes legacy readiness behavior while
retaining events. Enabling or re-enabling it moves existing Ready cards to Todo;
old receipts never become current authority again.
