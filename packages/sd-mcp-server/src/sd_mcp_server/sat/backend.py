from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from ..protocol import BridgeRPCError, ErrorCode

ALLOWED_SAT_OUTPUT_FORMATS = frozenset({"png", "tga", "exr", "tif", "jpg", "webp"})
MAX_SAT_VARIANTS = 64
MAX_SAT_TIMEOUT_SEC = 600.0
_SAFE_PARAM_NAME = re.compile(r"^[A-Za-z0-9_.$:-]{1,64}$")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_sat_path(
    raw_path: str,
    allowed_roots: list[Path],
    *,
    must_exist: bool = False,
    allow_overwrite: bool = False,
    expected_exts: Optional[set[str]] = None,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "Path must be a non-empty string.")

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute() and allowed_roots:
        candidate = allowed_roots[0] / candidate
    if any("{" in part or "}" in part for part in candidate.parts):
        raise _invalid("SAT expands brace patterns in paths. Use a literal workspace path.")
    if os.name == "nt" and any(":" in part for part in candidate.parts[1:]):
        raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid Windows file name.")

    resolved = candidate.resolve(strict=False)
    if not any(_is_within(resolved, root) for root in allowed_roots):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"SAT path '{raw_path}' resolves outside allowed workspace roots.",
            data={"allowed_roots": [str(r) for r in allowed_roots]},
        )
    parent_resolved = resolved if resolved in allowed_roots else resolved.parent.resolve(strict=False)
    if not any(_is_within(parent_resolved, root) for root in allowed_roots):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"SAT parent path of '{raw_path}' escapes allowed workspace roots.",
        )

    if expected_exts and resolved.suffix.lower() not in expected_exts:
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS,
            "INVALID_PARAMS",
            f"Expected file extension in {sorted(expected_exts)}, got '{resolved.suffix}'.",
        )
    if must_exist and not resolved.is_file():
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"Input file not found: '{resolved}'"
        )
    if not must_exist and not allow_overwrite and resolved.exists():
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Refusing to overwrite existing path '{resolved}' (pass allow_overwrite=true to replace).",
        )
    return resolved


_commit_lock = threading.Lock()


def _invalid(message: str) -> BridgeRPCError:
    return BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", message)


def _deadline(start: float, timeout: float) -> float:
    if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
        raise _invalid("timeout_sec must be a positive finite number.")
    return start + min(timeout, MAX_SAT_TIMEOUT_SEC)


def _run(cmd: list[str], deadline: float, error_type: str) -> None:
    remaining = deadline - time.monotonic()
    try:
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd[0], 0)
        # Keep verbose native logs out of the MCP process heap and stdio transport.
        with tempfile.TemporaryFile() as log:
            proc = subprocess.run(
                cmd,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=remaining,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode:
                log.seek(max(0, log.seek(0, os.SEEK_END) - 2048))
                message = log.read().decode("utf-8", errors="replace").strip()[-500:]
                raise BridgeRPCError(
                    ErrorCode.COMPUTE_FAILED, error_type, f"SAT exited with code {proc.returncode}: {message}"
                )
    except subprocess.TimeoutExpired as exc:
        raise BridgeRPCError(ErrorCode.COMPUTE_FAILED, "SAT_TIMEOUT", "SAT time budget exhausted.") from exc
    except OSError as exc:
        raise BridgeRPCError(ErrorCode.COMPUTE_FAILED, error_type, f"Cannot run SAT: {exc}") from exc


def _validate_target(target: Path, overwrite: bool) -> None:
    if target.is_symlink() or target.resolve() != target or (target.exists() and not target.is_file()):
        raise _invalid(f"Invalid SAT destination: {target}")
    if target.exists() and not overwrite:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", f"File already exists: {target}"
        )


@contextmanager
def _delivery(directory: Path, overwrite: bool):
    """Publish only this run's files. Keep unrelated files and recover originals on failure."""
    if type(overwrite) is not bool:
        raise _invalid("allow_overwrite must be a boolean.")
    work = None
    keep = False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=directory, prefix=".sat-"))
        jobs = []
        yield work, jobs
        with _commit_lock:
            for _, target in jobs:
                _validate_target(target, overwrite)
            committed = []
            try:
                for index, (src, target) in enumerate(jobs):
                    target.parent.mkdir(exist_ok=True)
                    backup = None
                    if overwrite and target.exists():
                        backup = work / f"{index}.bak"
                        shutil.copy2(target, backup)
                        os.replace(src, target)
                    elif os.name == "nt":
                        os.rename(src, target)
                    else:
                        os.link(src, target)
                    committed.append((target, backup))
            except OSError as exc:
                for target, backup in reversed(committed):
                    try:
                        if backup is None:
                            target.unlink(missing_ok=True)
                        else:
                            os.replace(backup, target)
                    except OSError:
                        keep = True
                if keep:
                    raise BridgeRPCError(
                        ErrorCode.RECOVERY_INCOMPLETE,
                        "RECOVERY_INCOMPLETE",
                        f"SAT rollback incomplete. Check backups in {work}.",
                    ) from exc
                raise
    except OSError as exc:
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED, "SAT_IO_ERROR", f"SAT file operation failed: {exc}"
        ) from exc
    finally:
        if work and not keep:
            shutil.rmtree(work, ignore_errors=True)


def _check_output(path: Path, error_type: str) -> None:
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED, error_type, f"Missing or empty SAT output: {path.name}"
        )


def _variant_values(var: dict[str, Any]) -> list[str]:
    cmd = []
    if "randomseed" in var and var["randomseed"] is not None:
        seed = var["randomseed"]
        if type(seed) is not int:
            raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "randomseed must be an integer.")
        cmd.extend(["--set-value", f"$randomseed@{seed}"])

    extra_params = var.get("params", {})
    if not isinstance(extra_params, dict):
        raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "variant params must be an object.")
    for k, v in extra_params.items():
        if not isinstance(k, str) or not _SAFE_PARAM_NAME.fullmatch(k):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"Invalid SAT parameter name: {k!r}"
            )
        if k.lower() in {"$outputsize", "$randomseed"} or k.startswith("-"):
            raise _invalid(f"Reserved SAT parameter: {k}")
        values = v if isinstance(v, list) else [v]
        if not values or any(
            not isinstance(x, (int, float, str))
            or (isinstance(x, float) and not math.isfinite(x))
            or "\x00" in str(x)
            for x in values
        ):
            raise _invalid(f"Invalid SAT value for {k}")
        val_str = ",".join(str(int(x)) if isinstance(x, bool) else str(x) for x in values)
        cmd.extend(["--set-value", f"{k}@{val_str}"])

    return cmd


class SATBackend:
    """Headless Substance Automation Toolkit (sbscooker / sbsrender) runner.

    Executes strictly via subprocess argument arrays (`shell=False`) with bounded
    timeouts and workspace root validation. Operates ONLY on saved disk files.
    """

    def __init__(
        self,
        *,
        allowed_roots: list[Path],
        sat_dir: Optional[Path] = None,
    ) -> None:
        self.allowed_roots = [Path(r).expanduser().resolve() for r in allowed_roots]
        env_sat = os.environ.get("SD_MCP_SAT_DIR", "").strip()
        self.sat_dir = Path(sat_dir or env_sat).expanduser().resolve() if sat_dir or env_sat else None

    def _find_binary(self, name: str) -> Optional[Path]:
        suffixes = (".exe", "") if os.name == "nt" else ("",)
        if self.sat_dir:
            for suf in suffixes:
                cand = self.sat_dir / f"{name}{suf}"
                if cand.is_file():
                    return cand.resolve()
            return None
        found = shutil.which(name + ".exe" if os.name == "nt" else name)
        return Path(found).resolve() if found else None

    def probe(self) -> dict[str, Any]:
        cooker = self._find_binary("sbscooker")
        renderer = self._find_binary("sbsrender")
        return {
            "backend": "sat_headless",
            "available": cooker is not None or renderer is not None,
            "sbscooker": str(cooker) if cooker else None,
            "sbsrender": str(renderer) if renderer else None,
            "note": "SAT headless backend operates strictly on saved .sbs/.sbsar files and cannot inspect unsaved Designer GUI state.",
        }

    def cook_sbs_to_sbsar(
        self,
        *,
        sbs_path: str,
        output_dir: str,
        output_name: Optional[str] = None,
        allow_overwrite: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        cooker = self._find_binary("sbscooker")
        if cooker is None:
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "sbscooker executable not found. Install Substance Automation Toolkit or set SD_MCP_SAT_DIR.",
            )

        src = validate_sat_path(
            sbs_path,
            self.allowed_roots,
            must_exist=True,
            allow_overwrite=True,
            expected_exts={".sbs"},
        )
        out_dir = validate_sat_path(output_dir, self.allowed_roots, allow_overwrite=True)
        if out_dir.exists() and not out_dir.is_dir():
            raise _invalid("output_dir must be a directory.")
        stem = output_name.strip() if (isinstance(output_name, str) and output_name.strip()) else src.stem
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", stem) or stem.startswith("-"):
            raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"Invalid output_name: {stem!r}")

        target_sbsar = out_dir / f"{stem}.sbsar"
        _validate_target(target_sbsar, allow_overwrite)
        t0 = time.monotonic()
        deadline = _deadline(t0, timeout_sec)
        with _delivery(out_dir, allow_overwrite) as (work, jobs):
            cmd = [str(cooker), "--inputs", str(src), "--output-path", str(work), "--output-name", stem]
            _run(cmd, deadline, "SAT_COOK_FAILED")
            result = work / target_sbsar.name
            _check_output(result, "SAT_COOK_FAILED")
            jobs.append((result, target_sbsar))

        return {
            "backend": "sat_headless",
            "tool": "sbscooker",
            "input_sbs": str(src),
            "output_sbsar": str(target_sbsar),
            "bytes": target_sbsar.stat().st_size,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    def render_sbsar_variants(
        self,
        *,
        sbsar_path: str,
        output_dir: str,
        format: str = "png",
        output_size_log2: int = 10,
        variants: Optional[list[dict[str, Any]]] = None,
        allow_overwrite: bool = False,
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        renderer = self._find_binary("sbsrender")
        if renderer is None:
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "sbsrender executable not found. Install Substance Automation Toolkit or set SD_MCP_SAT_DIR.",
            )

        fmt = str(format or "png").strip().lower()
        if fmt not in ALLOWED_SAT_OUTPUT_FORMATS:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"Unsupported SAT render format {fmt!r}. Allowed: {sorted(ALLOWED_SAT_OUTPUT_FORMATS)}",
            )
        if type(output_size_log2) is not int or not 4 <= output_size_log2 <= 12:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "output_size_log2 must be an integer between 4 (16px) and 12 (4096px).",
            )

        src = validate_sat_path(
            sbsar_path,
            self.allowed_roots,
            must_exist=True,
            allow_overwrite=True,
            expected_exts={".sbsar"},
        )
        out_dir = validate_sat_path(output_dir, self.allowed_roots, allow_overwrite=True)
        if out_dir.exists() and not out_dir.is_dir():
            raise _invalid("output_dir must be a directory.")

        variant_list = (
            variants if variants is not None else [{"name": "default", "randomseed": 0, "params": {}}]
        )
        if not isinstance(variant_list, list) or not 1 <= len(variant_list) <= MAX_SAT_VARIANTS:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"variants must contain 1 to {MAX_SAT_VARIANTS} entries.",
            )

        t0 = time.monotonic()
        deadline = _deadline(t0, timeout_sec)
        plans = []
        names = set()
        for idx, var in enumerate(variant_list):
            if not isinstance(var, dict):
                raise BridgeRPCError(
                    ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"variants[{idx}] must be an object."
                )
            vname = var.get("name", f"v{idx}")
            if not isinstance(vname, str):
                raise _invalid("Variant name must be a string.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vname):
                raise BridgeRPCError(
                    ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"Invalid variant name: {vname!r}"
                )

            if vname.casefold() in names:
                raise _invalid(f"Duplicate variant name: {vname}")
            names.add(vname.casefold())
            v_dir = out_dir / vname
            if v_dir.resolve() != v_dir or v_dir.is_symlink() or (v_dir.exists() and not v_dir.is_dir()):
                raise _invalid(f"Invalid variant directory: {v_dir}")
            if not allow_overwrite and v_dir.exists() and any(v_dir.iterdir()):
                raise BridgeRPCError(
                    ErrorCode.PERMISSION_DENIED,
                    "PERMISSION_DENIED",
                    f"Variant directory is non-empty: {v_dir}",
                )
            cmd = [
                str(renderer),
                "render",
                "--inputs",
                str(src),
                "--output-format",
                fmt,
                "--set-value",
                f"$outputsize@{output_size_log2},{output_size_log2}",
            ]
            cmd.extend(_variant_values(var))
            plans.append((vname, v_dir, cmd))

        rendered_variants = []
        with _delivery(out_dir, allow_overwrite) as (work, jobs):
            for name, destination, cmd in plans:
                staging = work / name
                staging.mkdir()
                _run([*cmd, "--output-path", str(staging)], deadline, "SAT_RENDER_FAILED")
                outputs = sorted(p for p in staging.iterdir() if p.suffix.lower() == "." + fmt)
                if not outputs:
                    raise BridgeRPCError(
                        ErrorCode.COMPUTE_FAILED,
                        "SAT_RENDER_FAILED",
                        f"SAT produced no {fmt} files for {name}.",
                    )
                files = []
                for path in outputs:
                    _check_output(path, "SAT_RENDER_FAILED")
                    target = destination / path.name
                    jobs.append((path, target))
                    files.append(str(target))
                rendered_variants.append({"name": name, "output_dir": str(destination), "files": files})

        return {
            "backend": "sat_headless",
            "tool": "sbsrender",
            "input_sbsar": str(src),
            "format": fmt,
            "resolution": 2**output_size_log2,
            "variants": rendered_variants,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
