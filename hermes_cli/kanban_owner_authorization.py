"""Task-owner provenance bound to an exact Kanban work packet."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class OwnerAuthorizationReceipt:
    owner_ref: str
    owner_type: str
    authorization_event: str
    decision: str
    authorized_at: int
    expires_at: Optional[int]
    revoked_at: Optional[int]
    packet_digest: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


def decode_owner_receipt(value: Optional[str]) -> Optional[OwnerAuthorizationReceipt]:
    try:
        raw = json.loads(value or "")
        if not isinstance(raw, dict):
            return None
        required_strings = (
            "owner_ref", "owner_type", "authorization_event", "decision", "packet_digest",
        )
        if any(not isinstance(raw.get(key), str) or not raw[key] for key in required_strings):
            return None
        if not isinstance(raw.get("authorized_at"), int):
            return None
        for key in ("expires_at", "revoked_at"):
            if raw.get(key) is not None and not isinstance(raw[key], int):
                return None
        return OwnerAuthorizationReceipt(
            owner_ref=raw["owner_ref"],
            owner_type=raw["owner_type"],
            authorization_event=raw["authorization_event"],
            decision=raw["decision"],
            authorized_at=raw["authorized_at"],
            expires_at=raw.get("expires_at"),
            revoked_at=raw.get("revoked_at"),
            packet_digest=raw["packet_digest"],
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def bind_owner_receipt(
    value: Mapping[str, Any], *, packet_digest: str,
) -> OwnerAuthorizationReceipt:
    """Validate controller provenance and bind it to Hermes's packet digest."""
    raw = dict(value)
    raw["packet_digest"] = packet_digest
    receipt = decode_owner_receipt(json.dumps(raw))
    if receipt is None:
        raise ValueError("owner_authorization_invalid")
    return receipt


def validate_owner_receipt(
    receipt: OwnerAuthorizationReceipt,
    *,
    now: int,
    expected_digest: str,
) -> Optional[str]:
    if receipt.packet_digest != expected_digest:
        return "owner_authorization_stale"
    if receipt.revoked_at is not None:
        return "owner_authorization_revoked"
    if receipt.expires_at is not None and receipt.expires_at <= now:
        return "owner_authorization_expired"
    valid_decisions = {"project": "active", "standing_system": "actionable"}
    if valid_decisions.get(receipt.owner_type) != receipt.decision:
        return "owner_authorization_inactive"
    return None
