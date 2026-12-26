"""On-demand, offline Bekko inference using this package's Windows CPU runtime."""

from __future__ import annotations

import atexit
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time

import numpy as np

from .vector_data import ASSETS, DIMENSION, verify_runtime

_HOST = "127.0.0.1"
_CONTEXT = 1024
_THREADS = 8
_START_TIMEOUT = 20
_MAX_RESPONSE = 128 * 1024


def _windows_job(pid: int):
    # pywin32 is installed with MCP on Windows. Closing the last handle ends the
    # worker even if the MCP client forcibly terminates its server.
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    info_class = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, info_class)
    limits["BasicLimitInformation"]["LimitFlags"] |= (
        win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    win32job.SetInformationJobObject(job, info_class, limits)
    process = win32api.OpenProcess(
        win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid
    )
    try:
        win32job.AssignProcessToJobObject(job, process)
    finally:
        process.Close()
    return job


class BekkoEncoder:
    """One authenticated, loopback-only worker, started on the first encode."""

    def __init__(self):
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._job = None
        self._token = self._alias = ""
        self._port = 0

    def _request(self, path: str, payload: dict | None = None) -> dict:
        conn = http.client.HTTPConnection(
            _HOST, self._port, timeout=2 if payload is None else 10
        )
        try:
            conn.request(
                "GET" if payload is None else "POST",
                path,
                body=None
                if payload is None
                else json.dumps(payload, ensure_ascii=False).encode(),
                headers={
                    "Authorization": "Bearer " + self._token,
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Embedding worker returned HTTP {response.status}.")
            return json.loads(response.read(_MAX_RESPONSE))
        finally:
            conn.close()

    def _start(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("The bundled embedding worker requires Windows x64.")
        verify_runtime()
        executable = ASSETS / "win-x64" / "llama-server.exe"
        with socket.socket() as listener:
            listener.bind((_HOST, 0))
            self._port = listener.getsockname()[1]
        # Do not inherit host settings, alternate backends, URLs or credentials.
        self._token = secrets.token_urlsafe(32)
        self._alias = "bekko-" + secrets.token_hex(16)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        env["LLAMA_API_KEY"] = self._token
        context = str(_CONTEXT)
        self._process = subprocess.Popen(
            [
                str(executable),
                "-m",
                str(ASSETS / "model.gguf"),
                "--host",
                _HOST,
                "--port",
                str(self._port),
                "--alias",
                self._alias,
                "--offline",
                "--no-ui",
                "--no-slots",
                "--cors-origins",
                "localhost",
                "--no-cache-prompt",
                "--embedding",
                "--pooling",
                "mean",
                "--embd-normalize",
                "2",
                "-ngl",
                "0",
                "-np",
                "1",
                "-t",
                str(_THREADS),
                "-tb",
                str(_THREADS),
                "-c",
                context,
                "-b",
                context,
                "-ub",
                context,
            ],
            env=env,
            cwd=executable.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        atexit.register(self.close)
        self._job = _windows_job(self._process.pid)
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError("Local embedding worker stopped during startup.")
            try:
                if self._request("/health").get("status") == "ok":
                    break
            except (OSError, RuntimeError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("Local embedding worker startup timed out.")
        # A port can be claimed between our bind and the worker's bind.
        model = self._request("/v1/models")["data"][0]
        if model["id"] != self._alias or model["meta"]["n_embd"] != DIMENSION:
            raise RuntimeError("Unexpected local embedding worker.")

    def encode(self, text: str, *, query: bool = False) -> np.ndarray:
        """Bekko uses the same raw text and built-in GGUF tokenizer for both roles."""
        with self._lock:
            try:
                if self._process is None or self._process.poll() is not None:
                    self.close()
                    self._start()
                result = self._request(
                    "/v1/embeddings",
                    {"input": text, "model": self._alias, "encoding_format": "float"},
                )
                vector = np.asarray(result["data"][0]["embedding"], dtype=np.float32)
                if vector.shape != (DIMENSION,) or not np.isfinite(vector).all():
                    raise RuntimeError("Invalid Bekko embedding.")
                norm = np.linalg.norm(vector)
                if not np.isfinite(norm) or norm < 1e-8:
                    raise RuntimeError("Invalid Bekko embedding norm.")
                return vector / norm
            except Exception as exc:
                self.close()
                raise RuntimeError("Local Bekko inference failed.") from exc

    def close(self) -> None:
        with self._lock:
            proc, self._process = self._process, None
            self._token = self._alias = ""
            self._port = 0
            if proc is None:
                return
            atexit.unregister(self.close)
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
            finally:
                if self._job is not None:
                    self._job.Close()
                    self._job = None
