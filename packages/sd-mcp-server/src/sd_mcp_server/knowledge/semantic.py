"""Hybrid retrieval over the immutable SD catalog. Never build an index at query time."""

from __future__ import annotations

import math
import re
import threading
from collections import Counter, defaultdict

import numpy as np

from .embedding import BekkoEncoder
from .index import Index, normalize
from .vectors import load_index


def _tokens(text):
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).casefold()
    for term in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text):
        if term.isascii() or len(term) == 1:
            yield term
        else:
            yield from (term[i : i + 2] for i in range(len(term) - 1))


class _Ranking:
    def __init__(self, docs: dict[str, str]):
        self.ids = list(docs)
        # BM25 on the same English terms and Chinese bigrams as the embeddings.
        postings = defaultdict(list)
        counts = {k: Counter(_tokens(s)) for k, s in docs.items()}
        average = sum(sum(row.values()) for row in counts.values()) / len(counts)
        for key, row in counts.items():
            norm = 1.2 * (0.25 + 0.75 * sum(row.values()) / average)
            for term, freq in row.items():
                postings[term].append((key, 2.2 * freq / (freq + norm)))
        self.postings = {}
        for term, rows in postings.items():
            idf = math.log((len(docs) + 1) / (len(rows) + 0.5))
            self.postings[term] = [(k, value * idf) for k, value in rows]

    def fuse(self, catalog, query, eligible, lexical, scores):
        dense = {
            key: float(value) for key, value in zip(self.ids, scores) if key in eligible
        }
        best = max(dense.values(), default=-1)
        # Prevent weak near-neighbours from turning unrelated questions into matches.
        if best < 0.42:
            return lexical, {}, {"mode": "keyword", "reason": "low_similarity"}
        floor = max(0.34, best - 0.12)
        nearby = sorted(
            (k for k, score in dense.items() if score >= floor),
            key=lambda k: (-dense[k], k),
        )[:12]
        bm25 = defaultdict(float)
        for term in dict.fromkeys(_tokens(query)):
            for key, weight in self.postings.get(term, ()):
                if key in eligible:
                    bm25[key] += weight
        words = sorted(bm25, key=lambda k: (-bm25[k], k))[:12]
        # Reciprocal rank fusion. Keep all explicit keyword hits for pagination.
        votes = {k: 1 / (10 + i) for i, k in enumerate(nearby, 1)}
        for matches in (words, lexical[:12]):
            for i, key in enumerate(matches, 1):
                if key in votes:
                    votes[key] += 0.35 / (10 + i)
        q = normalize(query)
        exact = [k for k in lexical if q in catalog.terms[k]]
        ordered = sorted(nearby, key=lambda k: (-votes[k], -dense[k], k))
        order = list(dict.fromkeys(exact + ordered + lexical))
        return order, {k: dense[k] for k in nearby}, {"mode": "hybrid"}


class SemanticSearch:
    """One lazily loaded matrix and worker per server, shared by its tool calls."""

    def __init__(self):
        self._encoder = BekkoEncoder()
        self._lock = threading.RLock()
        self._catalog = None
        self._ranking = None
        self._matrix = None

    def close(self):
        with self._lock:
            self._encoder.close()
            self._catalog = self._ranking = self._matrix = None

    def rank(self, catalog: Index, query: str, eligible: set[str], lexical: list[str]):
        with self._lock:
            try:
                if self._catalog is not catalog:
                    docs, matrix = load_index(catalog)
                    self._ranking = _Ranking(docs)
                    self._matrix = matrix
                    self._catalog = catalog
            except (OSError, ValueError, EOFError):
                return lexical, {}, {"mode": "keyword", "reason": "index_unavailable"}
            try:
                vector = self._encoder.encode(query, query=True)
            except (RuntimeError, OSError, ValueError):
                return lexical, {}, {"mode": "keyword", "reason": "engine_unavailable"}
            scores = np.einsum("ij,j->i", self._matrix, vector)
            return self._ranking.fuse(catalog, query, eligible, lexical, scores)
