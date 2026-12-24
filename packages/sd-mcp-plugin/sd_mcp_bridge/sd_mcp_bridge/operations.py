from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .protocol import BridgeRPCError, ErrorCode


def compute_params_digest(method: str, params: dict[str, Any]) -> str:
    # Exclude transport-only timeout so identical semantic requests match reliably.
    canonical_params = {k: v for k, v in params.items() if k not in ("timeout_ms",)}
    raw = json.dumps(
        {"method": method, "params": canonical_params},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass
class OperationRecord:
    instance_id: str
    caller_id: str
    operation_id: str
    method: str
    params_digest: str
    status: str = "queued"  # queued | running | succeeded | failed | cancelled
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: Optional[dict[str, Any]] = None
    error: Optional[dict[str, Any]] = None

    def to_status_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "instance_id": self.instance_id,
            "operation_id": self.operation_id,
            "method": self.method,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.result is not None:
            payload["result"] = self.result
        if self.error is not None:
            payload["error"] = self.error
        return payload


class OperationStore:
    """Thread-safe per-(instance, caller, operation_id) operation ledger.

    Enforces:
    - Idempotency: same operation_id + same params returns existing record, never re-executes.
    - Conflict detection: same operation_id + different params -> OPERATION_ID_CONFLICT (-32017).
    - Caller isolation: callers can only inspect their own operation records.
    - Safe eviction: queued/running records are never evicted.
    """

    def __init__(
        self,
        instance_id: str,
        max_records: int = 500,
        ttl_seconds: float = 3600.0,
    ) -> None:
        self.instance_id = instance_id
        self.max_records = max_records
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], OperationRecord] = {}

    def register_or_get(
        self,
        caller_id: str,
        operation_id: str,
        method: str,
        params: dict[str, Any],
    ) -> tuple[OperationRecord, bool]:
        """Returns (record, is_new). Raises BridgeRPCError on parameter conflict."""
        if (
            not isinstance(operation_id, str)
            or not operation_id.strip()
            or operation_id != operation_id.strip()
        ):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "Write operations must include a non-empty string 'operation_id'.",
            )
        digest = compute_params_digest(method, params)
        key = (caller_id, operation_id)
        with self._lock:
            self._evict_unlocked()
            existing = self._records.get(key)
            if existing is not None:
                if existing.params_digest != digest:
                    raise BridgeRPCError(
                        ErrorCode.OPERATION_ID_CONFLICT,
                        "OPERATION_ID_CONFLICT",
                        f"operation_id '{operation_id}' was already used with different request parameters.",
                        data={
                            "operation_id": operation_id,
                            "existing_status": existing.status,
                            "existing_method": existing.method,
                        },
                    )
                return existing, False

            if len(self._records) >= self.max_records:
                finished = [
                    (r.updated_at, k)
                    for k, r in self._records.items()
                    if r.status not in ("queued", "running")
                ]
                if not finished:
                    raise BridgeRPCError(ErrorCode.BUSY, "BUSY", "All operation slots are in use")
                del self._records[min(finished)[1]]
            rec = OperationRecord(
                instance_id=self.instance_id,
                caller_id=caller_id,
                operation_id=operation_id,
                method=method,
                params_digest=digest,
                status="queued",
            )
            self._records[key] = rec
            return rec, True

    def mark_running(self, caller_id: str, operation_id: str) -> None:
        with self._lock:
            rec = self._records.get((caller_id, operation_id))
            if rec is not None and rec.status == "queued":
                rec.status = "running"
                rec.updated_at = time.time()

    def mark_succeeded(self, caller_id: str, operation_id: str, result: dict[str, Any]) -> None:
        with self._lock:
            rec = self._records.get((caller_id, operation_id))
            if rec is not None:
                rec.status = "succeeded"
                rec.result = result
                rec.error = None
                rec.updated_at = time.time()

    def mark_failed(self, caller_id: str, operation_id: str, error_obj: dict[str, Any]) -> None:
        with self._lock:
            rec = self._records.get((caller_id, operation_id))
            if rec is not None:
                rec.status = "failed"
                rec.error = error_obj
                rec.updated_at = time.time()

    def mark_cancelled(self, caller_id: str, operation_id: str, reason: str) -> None:
        with self._lock:
            rec = self._records.get((caller_id, operation_id))
            if rec is not None and rec.status == "queued":
                rec.status = "cancelled"
                rec.error = {
                    "code": ErrorCode.MAIN_THREAD_TIMEOUT,
                    "message": reason,
                    "data": {"error_type": "MAIN_THREAD_TIMEOUT", "recovery": "not_started"},
                }
                rec.updated_at = time.time()

    def get_status(self, caller_id: str, operation_id: str) -> dict[str, Any]:
        with self._lock:
            self._evict_unlocked()
            rec = self._records.get((caller_id, operation_id))
            if rec is None:
                return {
                    "instance_id": self.instance_id,
                    "operation_id": operation_id,
                    "status": "unknown",
                    "reason": "Operation record not found for this caller or expired; inspect graph state before retrying.",
                }
            return rec.to_status_dict()

    def _evict_unlocked(self) -> None:
        now = time.time()
        expired_keys = [
            key
            for key, rec in self._records.items()
            if rec.status not in ("queued", "running") and (now - rec.updated_at) > self.ttl_seconds
        ]
        for key in expired_keys:
            del self._records[key]
