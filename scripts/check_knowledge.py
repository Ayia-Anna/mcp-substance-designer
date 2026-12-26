"""Audit source records and inspect effects of an edit across revisions and unlinked text."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages/sd-mcp-server/src"))
from sd_mcp_server.knowledge.index import Index, inferred, references, unique

SOURCE = "knowledge/material-recipes/"
# These terms are useful in the typed graph. As bare substrings in code they
# swamp the review queue. An explicit --term still searches for them.
GENERIC = frozenset(
    [
        "mask",
        "height",
        "scale",
        "mode",
        "output",
        "input",
        "input1",
        "source",
        "destination",
        "opacity",
        "opacitymult",
        "opacity_value",
        "angle",
        "intensity",
        "strength",
        "color",
        "metallic",
        "normal",
        "roughness",
        "basecolor",
        "position",
        "contrast",
        "balance",
        "params",
        "inputs",
        "outputs",
        "tile",
        "levels",
        "blend",
        "levelinlow",
        "levelinhigh",
        "leveloutlow",
        "levelouthigh",
        "sbs::compositing::blend",
        "sbs::compositing::levels",
    ]
)


def source(rev=None):
    def read(path):
        if not rev:
            return json.loads((ROOT / path).read_text(encoding="utf8"))
        return json.loads(
            subprocess.check_output(["git", "show", f"{rev}:{path}"], cwd=ROOT)
        )

    recipes = read(SOURCE + "recipes.json")["recipes"]
    if rev and not subprocess.check_output(
        ["git", "ls-tree", "--name-only", rev, "--", SOURCE + "materials.json"],
        cwd=ROOT,
    ):
        return None, recipes
    return read(SOURCE + "materials.json"), recipes


def records(data, recipes):
    rows = unique(data["entries"] + data.get("recipes", [])) if data else {}
    for rec in recipes:
        rid = rec["id"]
        metadata = {k: rec[k] for k in ("revision", "links") if k in rec}
        rows[rid] = dict(rows.get(rid, {}), recipe=rec, **metadata)
    return rows


def changes(before, after):
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    stale = [
        k
        for k in changed & before.keys() & after.keys()
        if before[k].get("revision", 0) >= after[k]["revision"]
    ]
    return changed, sorted(stale)


def scan(terms, files):
    """Literal hits require review, not blind replacement."""
    hits = {}
    terms = {t for t in terms if t.strip()}
    if not terms:
        return hits

    def pattern(token):
        if token.isascii():
            return r"(?<![a-zA-Z0-9])" + re.escape(token) + r"(?![a-zA-Z0-9])"
        return re.escape(token)

    matcher = re.compile(
        "|".join(pattern(t) for t in sorted(terms, key=lambda t: (-len(t), t))),
        re.IGNORECASE,
    )
    for path, content in files:
        matched = sorted({m[0].casefold() for m in matcher.finditer(content)})
        if matched:
            hits[path] = matched
    return hits


def sources():
    for folder in ("packages", "tests", "knowledge", "scripts", "integrations"):
        for path in (ROOT / folder).rglob("*"):
            if (
                path.suffix.lower() in {".py", ".md", ".json", ".toml"}
                and path.is_file()
            ):
                yield path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf8")
    yield "README.md", (ROOT / "README.md").read_text(encoding="utf8")


def impact(snapshot, previous=None, ids=(), terms=(), files=()):
    data, recipes = snapshot
    old, prior = previous or snapshot
    now = records(data, recipes)
    before = records(old, prior)
    changed, stale = changes(before, now)
    seeds = changed | set(ids)
    if set(ids) - before.keys() - now.keys():
        raise ValueError("Unknown ID in impact request")
    tokens = set(seeds)
    for key in seeds:
        for row in (before.get(key, {}), now.get(key, {})):
            rec = row.get("recipe", {})
            tokens.update(row.get("terms", []))
            tokens.update(row.get("nodes", []))
            tokens.update(row.get("ports", []))
            tokens.update(rec.get("aliases", []))
            tokens.update(rec.get("outputs", {}))
            for node in rec.get("batch_dsl", {}).get("nodes", []):
                tokens.add(node["type"])
                tokens.add(node["ref"])
                tokens.update(node.get("params", {}))
    tokens = {t for t in tokens if t.casefold() not in GENERIC} | set(terms)
    # Scan record contents without links, independently of the declared dependency walk.
    implicit = set()
    current = Index(data, recipes)
    # Historical records can predate the current schema. Read their edges
    # without requiring them to satisfy today's validation rules.
    parents = {k: set(v) for k, v in current.parents.items()}
    for key, row in before.items():
        if "links" in row:
            for child in references(row):
                parents.setdefault(child, set()).add(key)
    for pack, items in ((old, prior), snapshot):
        rows = records(pack, items)
        implicit.update(
            scan(
                tokens,
                (
                    (
                        k,
                        json.dumps(
                            {f: v for f, v in r.items() if f != "links"},
                            ensure_ascii=False,
                        ),
                    )
                    for k, r in rows.items()
                ),
            )
        )
        if not pack:
            for r in items:
                if inferred(r, unique(data["entries"])) & seeds:
                    implicit.add(r["id"])

    def expand(roots):
        seen = set(roots)
        todo = list(seen)
        while todo:
            fresh = parents.get(todo.pop(), set()) - seen
            seen.update(fresh)
            todo.extend(fresh)
        return seen

    declared = expand(seeds)
    extra = expand(implicit) - declared
    return {
        "changed": sorted(changed),
        "revision_errors": stale,
        "dependencies": sorted(declared),
        "review_candidates": sorted(extra),
        "files_to_review": scan(tokens, files),
    }


def neighbors(catalog, seeds, known):
    """Review similar entries without running the model or changing links."""
    from sd_mcp_server.knowledge.vectors import load_index

    docs, matrix = load_index(catalog)
    positions = {k: i for i, k in enumerate(docs)}
    candidates = {}
    for seed in sorted(seeds & positions.keys()):
        excluded = known | {seed} | catalog.edges[seed]
        scores = matrix @ matrix[positions[seed]]
        similar = [
            (key, float(scores[i]))
            for key, i in positions.items()
            if key not in excluded and scores[i] >= 0.55
        ]
        if similar:
            candidates[seed] = [
                {"id": k, "similarity": round(score, 4)}
                for k, score in sorted(similar, key=lambda pair: (-pair[1], pair[0]))[
                    :4
                ]
            ]
    return {"candidates": candidates, "absent_seeds": sorted(seeds - positions.keys())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", help="Compare with this Git commit, including removed IDs"
    )
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--term", action="append", default=[])
    parser.add_argument(
        "--neighbors",
        action="store_true",
        help="Review related IDs using the shipped vectors.",
    )
    args = parser.parse_args()
    base = None
    if args.base:
        sha = subprocess.check_output(
            [
                "git",
                "rev-parse",
                "--verify",
                "--end-of-options",
                args.base + "^{commit}",
            ],
            cwd=ROOT,
            text=True,
        ).strip()
        base = source(sha)
    snapshot = source()
    report = impact(snapshot, base, args.id, args.term, sources())
    if args.neighbors:
        try:
            report["semantic_review"] = neighbors(
                Index(*snapshot),
                set(report["changed"]) | set(args.id),
                set(report["dependencies"]),
            )
        except (OSError, ValueError, EOFError):
            parser.error(
                "Missing or stale vectors. Run scripts/build_vector_index.py first."
            )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["revision_errors"]))


if __name__ == "__main__":
    sys.exit(main())
