from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
from contextlib import contextmanager
import time
from pathlib import Path
from typing import Any, Optional

from .protocol import BRIDGE_PROTOCOL_VERSION


def get_state_dir() -> Path:
    env_dir = os.environ.get("SD_MCP_STATE_DIR")
    if env_dir:
        base = Path(env_dir).expanduser().resolve()
    else:
        base = Path.home() / ".sd_mcp"
    base.mkdir(parents=True, exist_ok=True)
    _restrict_dir_permissions(base)
    return base


def _restrict_dir_permissions(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _restrict_file_permissions(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    _restrict_dir_permissions(target.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _restrict_file_permissions(tmp_path)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                STILL_ACTIVE = 259
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


class InstanceRegistry:
    """Manages local instance discovery metadata and private per-instance auth tokens.

    Tokens are stored separately in `<state_dir>/tokens/<instance_id>.token` and
    are never written into `instances.json` or returned by discovery/status RPCs.
    """

    def __init__(self, state_dir: Optional[Path] = None) -> None:
        self.state_dir = state_dir or get_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _restrict_dir_permissions(self.state_dir)
        self.tokens_dir = self.state_dir / "tokens"
        self.tokens_dir.mkdir(parents=True, exist_ok=True)
        _restrict_dir_permissions(self.tokens_dir)
        self.instances_file = self.state_dir / "instances.json"
        self._lock = threading.Lock()

    @staticmethod
    def generate_instance_id() -> str:
        return f"sd_{os.getpid()}_{secrets.token_hex(4)}"

    @staticmethod
    def generate_auth_token() -> str:
        return secrets.token_urlsafe(32)

    def token_path(self, instance_id: str) -> Path:
        safe_id = "".join(ch for ch in instance_id if ch.isalnum() or ch in ("_", "-"))
        if safe_id != instance_id or not safe_id:
            raise ValueError(f"Invalid instance_id: {instance_id!r}")
        return self.tokens_dir / f"{safe_id}.token"

    @contextmanager
    def _exclusive_update(self):
        # Atomic rename alone cannot serialize read/modify/write across Designers.
        with self._lock, (self.state_dir / "instances.lock").open("a+b") as fh:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    def register(
        self,
        *,
        instance_id: str,
        auth_token: str,
        host: str,
        port: int,
        designer_version: str,
        qt_binding: str,
    ) -> dict[str, Any]:
        entry = {
            "instance_id": instance_id,
            "host": host,
            "port": port,
            "pid": os.getpid(),
            "designer_version": designer_version,
            "qt_binding": qt_binding,
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "started_at": time.time(),
        }
        with self._exclusive_update():
            _atomic_write_text(self.token_path(instance_id), auth_token)
            data = self._read_unlocked()
            # Prune dead processes or stale records occupying the same host:port
            cleaned: dict[str, Any] = {}
            for iid, rec in data.items():
                if not isinstance(rec, dict):
                    continue
                if iid == instance_id:
                    continue
                if rec.get("host") == host and rec.get("port") == port:
                    continue
                pid = rec.get("pid", 0)
                if type(pid) is not int:
                    continue
                if pid and not _pid_is_alive(pid):
                    self._remove_token_quietly(iid)
                    continue
                cleaned[iid] = rec
            cleaned[instance_id] = entry
            _atomic_write_text(self.instances_file, json.dumps({"instances": cleaned}, indent=2))
        return entry

    def unregister(self, instance_id: str) -> None:
        with self._exclusive_update():
            data = self._read_unlocked()
            if instance_id in data:
                del data[instance_id]
                _atomic_write_text(self.instances_file, json.dumps({"instances": data}, indent=2))
            self._remove_token_quietly(instance_id)

    def list_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._read_unlocked()
            return list(data.values())

    def read_token(self, instance_id: str) -> Optional[str]:
        path = self.token_path(instance_id)
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return None

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.instances_file.exists():
            return {}
        try:
            raw = json.loads(self.instances_file.read_text(encoding="utf-8"))
            instances = raw.get("instances", {})
            return instances if isinstance(instances, dict) else {}
        except (OSError, json.JSONDecodeError, AttributeError):
            return {}

    def _remove_token_quietly(self, instance_id: str) -> None:
        try:
            self.token_path(instance_id).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
