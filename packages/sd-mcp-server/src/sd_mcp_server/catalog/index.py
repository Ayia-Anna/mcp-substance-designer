from __future__ import annotations

import json
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Optional
from urllib.parse import quote

from .atomic_nodes import ATOMIC_NODES, ATOMIC_NODES_BY_URI, canonical_uri
from .sbs_xml_parser import SBSParseError, parse_sbs_file

CATALOG_FORMAT_VERSION = 1


def make_library_uri(alias: str, rel_path: str, graph_id: str) -> str:
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    enc_alias = quote(alias, safe="")
    enc_rel = "/".join(quote(seg, safe="._-") for seg in norm_rel.split("/"))
    enc_gid = quote(graph_id, safe="._-")
    return f"library://{enc_alias}/{enc_rel}#{enc_gid}"


class NodeCatalog:
    """Offline XML node catalog with incremental fingerprinting and semantic search."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.cache_file = state_dir / f"catalog_v{CATALOG_FORMAT_VERSION}.json"
        self.designer_version: str = "unknown"
        self.roots: dict[str, str] = {}
        # file_key ("alias/rel") -> {"mtime": float, "size": int, "entries": list[dict]}
        self._file_records: dict[str, dict[str, Any]] = {}
        self._parse_errors: dict[str, str] = {}
        self._entries_by_uri: dict[str, dict[str, Any]] = dict(ATOMIC_NODES_BY_URI)
        self._load_cache()

    def _rebuild_uri_index(self) -> None:
        index: dict[str, dict[str, Any]] = dict(ATOMIC_NODES_BY_URI)
        for rec in self._file_records.values():
            for entry in rec.get("entries", []):
                uri = entry.get("type_uri")
                if uri:
                    index[uri] = entry
        self._entries_by_uri = index

    def _load_cache(self) -> None:
        if not self.cache_file.exists():
            return
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if raw.get("format_version") != CATALOG_FORMAT_VERSION:
                return
            self.designer_version = str(raw.get("designer_version", "unknown"))
            self.roots = dict(raw.get("roots", {}))
            self._file_records = dict(raw.get("files", {}))
            self._parse_errors = dict(raw.get("errors", {}))
            self._rebuild_uri_index()
        except (OSError, ValueError, TypeError, AttributeError):
            self._file_records = {}
            self._parse_errors = {}
            self._rebuild_uri_index()

    def _save_cache(self) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": CATALOG_FORMAT_VERSION,
            "designer_version": self.designer_version,
            "roots": self.roots,
            "updated_at": time.time(),
            "files": self._file_records,
            "errors": self._parse_errors,
        }
        # Concurrent Codex and Antigravity refreshes must never share a staging file.
        with NamedTemporaryFile(dir=self.cache_file.parent, delete=False) as fh:
            tmp = Path(fh.name)
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        finally:
            tmp.unlink(missing_ok=True)

    def refresh(
        self,
        roots: dict[str, Path],
        *,
        designer_version: str = "unknown",
        max_files: int = 2000,
    ) -> dict[str, Any]:
        """Incrementally scan registered .sbs directories, updating changed files and pruning deleted ones."""
        norm_roots = {alias: str(Path(p).expanduser().resolve()) for alias, p in roots.items()}
        version_changed = designer_version != self.designer_version
        self.designer_version = designer_version
        previous_roots = self.roots
        self.roots = norm_roots

        truncated = False
        seen_keys: set[str] = set()
        scanned = 0
        reused = 0
        failed = 0
        new_errors: dict[str, str] = {}

        for alias, root_str in norm_roots.items():
            root_path = Path(root_str)
            if not root_path.is_dir():
                continue
            for sbs_path in sorted(root_path.rglob("*.sbs")):
                if len(seen_keys) >= max_files:
                    truncated = True
                    break
                if sbs_path.is_symlink():
                    continue
                try:
                    resolved = sbs_path.resolve(strict=True)
                    rel = resolved.relative_to(root_path).as_posix()
                except (OSError, ValueError):
                    continue

                file_key = f"{alias}/{rel}"
                seen_keys.add(file_key)
                try:
                    st = resolved.stat()
                except OSError:
                    continue

                prev = self._file_records.get(file_key)
                if (
                    not version_changed
                    and previous_roots.get(alias) == root_str
                    and prev is not None
                    and prev.get("mtime_ns") == st.st_mtime_ns
                    and prev.get("size") == st.st_size
                ):
                    reused += 1
                    continue

                try:
                    graphs = parse_sbs_file(resolved)
                    entries: list[dict[str, Any]] = []
                    for g in graphs:
                        uri = make_library_uri(alias, rel, g["identifier"])
                        entries.append(
                            {
                                "type_uri": uri,
                                "kind": "library",
                                "library_alias": alias,
                                "package_rel_path": rel,
                                **g,
                            }
                        )
                    self._file_records[file_key] = {
                        "mtime_ns": st.st_mtime_ns,
                        "size": st.st_size,
                        "entries": entries,
                    }
                    scanned += 1
                except (SBSParseError, OSError) as exc:
                    new_errors[file_key] = str(exc)
                    self._file_records.pop(file_key, None)
                    failed += 1

        # Prune deleted files or removed roots
        removed_keys = [k for k in self._file_records if k not in seen_keys]
        for k in removed_keys:
            del self._file_records[k]

        self._parse_errors = new_errors
        self._rebuild_uri_index()
        self._save_cache()

        return {
            "designer_version": self.designer_version,
            "roots": self.roots,
            "total_nodes": len(self._entries_by_uri),
            "atomic_nodes": len(ATOMIC_NODES),
            "library_nodes": len(self._entries_by_uri) - len(ATOMIC_NODES),
            "truncated": truncated,
            "files_scanned": scanned,
            "files_reused_from_cache": reused,
            "files_removed": len(removed_keys),
            "files_failed": failed,
            "parse_errors_sample": dict(list(new_errors.items())[:10]),
        }

    def get_entry(self, type_uri: str) -> Optional[dict[str, Any]]:
        return self._entries_by_uri.get(canonical_uri(type_uri))

    def list_atomic_nodes(self) -> list[dict[str, Any]]:
        return list(ATOMIC_NODES)

    def list_categories(self) -> dict[str, Any]:
        counts: dict[str, list[dict[str, str]]] = {}
        for entry in self._entries_by_uri.values():
            if entry.get("hide_in_library"):
                continue
            cat = str(entry.get("category") or "Uncategorized")
            counts.setdefault(cat, []).append(
                {
                    "type_uri": entry["type_uri"],
                    "label": str(entry.get("label", entry["identifier"])),
                    "kind": str(entry.get("kind", "library")),
                }
            )
        summary = {}
        for cat in sorted(counts):
            items = sorted(counts[cat], key=lambda x: x["label"].lower())
            summary[cat] = {
                "count": len(items),
                "sample_nodes": items[:10],
            }
        return {
            "total_visible_nodes": sum(v["count"] for v in summary.values()),
            "categories": summary,
        }

    def search(
        self,
        query: str,
        *,
        category: Optional[str] = None,
        limit: int = 15,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        q = query.strip().lower()
        tokens = [t for t in re.split(r"[\s/_:.-]+", q) if t]
        cat_filter = category.strip().lower() if category else None

        scored: list[tuple[float, dict[str, Any]]] = []
        for entry in self._entries_by_uri.values():
            if not include_hidden and entry.get("hide_in_library"):
                continue
            entry_cat = str(entry.get("category") or "").lower()
            if cat_filter and cat_filter not in entry_cat:
                continue

            ident = str(entry.get("identifier", "")).lower()
            label = str(entry.get("label", "")).lower()
            uri = str(entry.get("type_uri", "")).lower()
            desc = str(entry.get("description", "")).lower()
            tags_str = " ".join(str(t).lower() for t in entry.get("tags", []))

            if not tokens:
                score = 1.0
            else:
                score = 0.0
                if q == ident or q == label or q == uri:
                    score += 100.0
                if q in label:
                    score += 40.0
                if q in ident:
                    score += 35.0
                matched_tokens = 0
                for tok in tokens:
                    tok_hit = False
                    if tok == ident or tok in label.split():
                        score += 20.0
                        tok_hit = True
                    elif tok in label or tok in ident:
                        score += 12.0
                        tok_hit = True
                    elif tok in tags_str or tok in entry_cat:
                        score += 8.0
                        tok_hit = True
                    elif tok in desc or tok in uri:
                        score += 4.0
                        tok_hit = True
                    if tok_hit:
                        matched_tokens += 1
                if matched_tokens == 0:
                    continue
                if matched_tokens == len(tokens):
                    score += 15.0
                if entry.get("kind") == "atomic":
                    score += 1.0

            scored.append((score, entry))

        scored.sort(key=lambda item: (-item[0], str(item[1].get("label", "")).lower()))
        results: list[dict[str, Any]] = []
        for score, entry in scored[: max(1, min(100, int(limit)))]:
            connectable_in = [
                {"id": p["id"], "channel": p.get("channel", "any")}
                for p in entry.get("inputs", [])
                if p.get("connectable")
            ]
            outputs = [{"id": p["id"], "channel": p.get("channel", "any")} for p in entry.get("outputs", [])]
            results.append(
                {
                    "type_uri": entry["type_uri"],
                    "kind": entry["kind"],
                    "identifier": entry["identifier"],
                    "label": entry.get("label", entry["identifier"]),
                    "category": entry.get("category", ""),
                    "description": entry.get("description", ""),
                    "connectable_inputs": connectable_in,
                    "outputs": outputs,
                    "score": round(score, 2),
                }
            )
        return results
