"""Owner-authorization receipt domain tests."""

from __future__ import annotations

import json

from hermes_cli.kanban_owner_authorization import (
    OwnerAuthorizationReceipt,
    decode_owner_receipt,
    validate_owner_receipt,
)


def _receipt(**overrides) -> OwnerAuthorizationReceipt:
    values = {
        "owner_ref": "Projects/Synthetic.md",
        "owner_type": "project",
        "authorization_event": "release-1",
        "decision": "active",
        "authorized_at": 1_700_000_000,
        "expires_at": 1_800_000_000,
        "revoked_at": None,
        "packet_digest": "a" * 64,
    }
    values.update(overrides)
    return OwnerAuthorizationReceipt(**values)


def test_valid_project_and_standing_system_receipts_are_accepted():
    assert validate_owner_receipt(_receipt(), now=1_750_000_000, expected_digest="a" * 64) is None
    standing = _receipt(owner_type="standing_system", decision="actionable")
    assert validate_owner_receipt(standing, now=1_750_000_000, expected_digest="a" * 64) is None


def test_receipt_round_trip_is_canonical():
    encoded = _receipt().to_json()
    assert encoded == json.dumps(json.loads(encoded), sort_keys=True, separators=(",", ":"))
    assert decode_owner_receipt(encoded) == _receipt()


def test_missing_or_malformed_receipt_fails_closed():
    assert decode_owner_receipt(None) is None
    assert decode_owner_receipt("not-json") is None
    assert decode_owner_receipt('{"owner_type":"project"}') is None


def test_digest_expiry_revocation_and_decision_have_stable_reasons():
    cases = [
        (_receipt(packet_digest="b" * 64), "owner_authorization_stale"),
        (_receipt(expires_at=1_700_000_001), "owner_authorization_expired"),
        (_receipt(revoked_at=1_700_000_001), "owner_authorization_revoked"),
        (_receipt(decision="ready"), "owner_authorization_inactive"),
    ]
    for receipt, expected in cases:
        assert validate_owner_receipt(
            receipt, now=1_750_000_000, expected_digest="a" * 64,
        ) == expected
