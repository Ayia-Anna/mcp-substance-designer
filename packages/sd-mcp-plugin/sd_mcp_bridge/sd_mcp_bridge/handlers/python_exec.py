from __future__ import annotations

import contextlib
import hashlib
import io
import json
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from ..protocol import BridgeRPCError, ErrorCode
from ..sd_env import SDEnv
from ..sdk_errors import SDK_ERRORS

ApprovalCallback = Callable[[str, str], bool]  # (code_preview, code_sha256) -> approved


class PermissionController:
    """Thread-safe permission & redacted audit ledger for high-privilege plugin actions.

    Enforces DESIGN.md Section 12.1:
    - `allow_execute_python` defaults to False.
    - Revoking takes effect immediately (re-checked right before execution).
    - Requires per-call user approval callback for every Python execution.
    - Audit log stores ONLY redacted metadata (method, code digest, elapsed_ms, outcome),
      never raw source code, tokens, full paths, or tracebacks.
    """

    def __init__(
        self,
        *,
        allow_execute_python: bool = False,
        approval_callback: Optional[ApprovalCallback] = None,
        max_audit_entries: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._allow_execute_python = allow_execute_python is True
        self._approval_callback = approval_callback
        self._audit: deque[dict[str, Any]] = deque(maxlen=max_audit_entries)
        self._listeners: list[Callable[[bool], None]] = []

    @property
    def allow_execute_python(self) -> bool:
        with self._lock:
            return self._allow_execute_python

    def set_allow_execute_python(self, enabled: bool) -> None:
        with self._lock:
            self._generation += 1
            self._allow_execute_python = enabled is True
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(bool(enabled))
            except Exception:
                pass

    def set_approval_callback(self, cb: Optional[ApprovalCallback]) -> None:
        with self._lock:
            self._generation += 1
            self._approval_callback = cb

    def add_listener(self, cb: Callable[[bool], None]) -> None:
        with self._lock:
            self._listeners.append(cb)

    def record_audit(
        self,
        *,
        method: str,
        outcome: str,
        elapsed_ms: int,
        digest: Optional[str] = None,
    ) -> None:
        entry: dict[str, Any] = {
            "timestamp": time.time(),
            "method": method,
            "outcome": outcome,
            "elapsed_ms": int(elapsed_ms),
        }
        if digest:
            entry["code_sha256"] = digest
        with self._lock:
            self._audit.append(entry)

    def get_audit_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return [entry.copy() for entry in self._audit]

    def authorize_python_execution(self, code: str, *, transport: str = "stdio") -> str:
        """Verify session toggle, local stdio-only transport, and per-call approval. Returns code SHA-256."""
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        if transport != "stdio":
            self.record_audit(method="developer.execute_python", outcome="denied_transport", elapsed_ms=0, digest=digest)
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "sd_execute_python is disabled over non-stdio transports (HTTP forbidden).",
            )

        with self._lock:
            enabled = self._allow_execute_python
            approver = self._approval_callback
            generation = self._generation

        if not enabled:
            self.record_audit(method="developer.execute_python", outcome="denied_disabled", elapsed_ms=0, digest=digest)
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "sd_execute_python is disabled in the Substance Designer MCP Bridge panel.",
            )

        if approver is None:
            self.record_audit(method="developer.execute_python", outcome="denied_no_approver", elapsed_ms=0, digest=digest)
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "sd_execute_python requires interactive per-call approval in Designer UI; no approval handler is active.",
            )

        approved = False
        try:
            approved = approver(code, digest) is True
        except Exception as exc:
            self.record_audit(method="developer.execute_python", outcome="denied_prompt_error", elapsed_ms=0, digest=digest)
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED",
                "Designer could not display or complete the approval dialog.",
                data={"reason": "approval_dialog_error", "exception_type": type(exc).__name__},
            ) from exc

        # Re-check toggle after dialog returns in case user revoked mid-prompt!
        with self._lock:
            valid = self._allow_execute_python and self._generation == generation
        if not approved or not valid:
            self.record_audit(method="developer.execute_python", outcome="denied_user", elapsed_ms=0, digest=digest)
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "Python execution was declined or revoked by the user.",
            )
        return digest


class _BoundedOutput(io.StringIO):
    def write(self, text: str) -> int:
        super().write(text[:max(0, 16384 - self.tell())])
        return len(text)


class PythonExecHandler:
    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        permissions: PermissionController,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.permissions = permissions

    def execute_python(self, params: dict[str, Any]) -> dict[str, Any]:
        code = params.get("code")
        wrap_undo = params.get("wrap_undo", True)
        if type(wrap_undo) is not bool:
            raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "wrap_undo must be a boolean.")
        undo_label = str(params.get("undo_label") or "MCP: Execute Python")
        transport = str(params.get("transport") or "").strip().lower()

        if not isinstance(code, str) or not code.strip():
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "execute_python requires non-empty string 'code'.",
            )
        if len(code.encode("utf-8")) > 65536:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "execute_python code exceeds 64 KiB safety limit.",
            )

        digest = self.permissions.authorize_python_execution(code, transport=transport)
        t0 = time.monotonic()
        stdout_buf = _BoundedOutput()
        exec_globals: dict[str, Any] = {
            "__builtins__": __builtins__,
            "sd_env": self.env,
            "result": None,
        }
        try:
            try:
                exec_globals["sd"] = self.env.sd
            except Exception:
                pass

            with contextlib.redirect_stdout(stdout_buf):
                if wrap_undo:
                    with self.env.undo_group(undo_label):
                        exec(compile(code, "<sd_mcp_exec>", "exec"), exec_globals, exec_globals)
                else:
                    exec(compile(code, "<sd_mcp_exec>", "exec"), exec_globals, exec_globals)

            ret = exec_globals.get("result")
            if not isinstance(ret, (type(None), bool, int, float, str, list, dict)):
                ret = repr(ret)
            json.dumps(ret, allow_nan=False)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.permissions.record_audit(
                method="developer.execute_python",
                outcome="succeeded",
                elapsed_ms=elapsed_ms,
                digest=digest,
            )
            return {
                "instance_id": self.instance_id,
                "code_sha256": digest,
                "stdout": stdout_buf.getvalue(),
                "return_value": ret,
                "elapsed_ms": elapsed_ms,
            }
        except (*SDK_ERRORS, SystemExit, KeyboardInterrupt) as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.permissions.record_audit(
                method="developer.execute_python",
                outcome="failed",
                elapsed_ms=elapsed_ms,
                digest=digest,
            )
            raise BridgeRPCError(
                ErrorCode.INTERNAL_ERROR,
                "PYTHON_EXECUTION_ERROR",
                f"Python execution failed: {exc}",
                data={"code_sha256": digest, "stdout": stdout_buf.getvalue()[:4096]},
            ) from exc
