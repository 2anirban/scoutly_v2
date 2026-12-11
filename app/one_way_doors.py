"""
Thread-safe, TTL-pruned, single-use, payload-bound One-Way Door Approval Store.
Irreversible actions (like DELETE /candidates/{id}) are HARD BLOCKED without valid human approval.
"""
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass

ONE_WAY_DOORS = {"delete_candidate"}


class OneWayDoorBlockedError(PermissionError):
    """Raised when an irreversible action lacks valid out-of-band human approval."""


@dataclass
class HumanApproval:
    approval_id: str
    action_name: str
    payload_sha256: str
    approved_by_user_id: int
    expires_at: float
    consumed: bool = False


class ApprovalStore:
    def __init__(self, ttl_seconds: int = 300) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._records: dict[str, HumanApproval] = {}

    @staticmethod
    def _hash_payload(payload: dict) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _prune_expired_locked(self, now: float) -> None:
        expired = [k for k, v in self._records.items() if v.expires_at <= now or v.consumed]
        for key in expired:
            self._records.pop(key, None)

    def grant_approval(self, *, action_name: str, payload: dict, approved_by_user_id: int) -> HumanApproval:
        if action_name not in ONE_WAY_DOORS:
            raise OneWayDoorBlockedError(f"Unknown One-Way Door action: {action_name}")
        now = time.monotonic()
        approval_id = f"apr_{secrets.token_urlsafe(18)}"
        record = HumanApproval(
            approval_id=approval_id,
            action_name=action_name,
            payload_sha256=self._hash_payload(payload),
            approved_by_user_id=approved_by_user_id,
            expires_at=now + self._ttl_seconds,
        )
        with self._lock:
            self._prune_expired_locked(now)
            self._records[approval_id] = record
        return record

    def consume_approval(
        self,
        *,
        approval_id: str | None,
        action_name: str,
        payload: dict,
        actor_user_id: int,
    ) -> HumanApproval:
        if not approval_id:
            raise OneWayDoorBlockedError(f"BLOCKED One-Way Door '{action_name}': missing X-Approval-Id.")
        now = time.monotonic()
        expected_hash = self._hash_payload(payload)
        with self._lock:
            record = self._records.get(approval_id)
            if not record or record.consumed or record.expires_at <= now:
                self._prune_expired_locked(now)
                raise OneWayDoorBlockedError(
                    f"BLOCKED One-Way Door '{action_name}': invalid, expired, or already-used approval."
                )
            if (
                record.action_name != action_name
                or record.payload_sha256 != expected_hash
                or record.approved_by_user_id != actor_user_id
            ):
                raise OneWayDoorBlockedError(
                    f"BLOCKED One-Way Door '{action_name}': approval does not match action/payload/owner."
                )
            record.consumed = True
            self._prune_expired_locked(now)
            return record


approval_store = ApprovalStore(ttl_seconds=300)
