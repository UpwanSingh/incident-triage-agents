"""Tiny BM25 search, written out so it is easy to inspect. Used for runbooks and past incidents."""
from __future__ import annotations

import math
import re
from collections import Counter
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

RUNBOOK_DIR = Path(__file__).parent / "knowledge" / "runbooks"
VECTORS = Path(__file__).parent / "knowledge" / "runbook_vectors.json"
EMBED_MODEL = os.environ.get("EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 256
_TOKEN = re.compile(r"[a-z0-9_]+")
_STOP = set("the a an and or of to in on for is are be with by it this that from at as if not no do".split())


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1]


@dataclass
class Doc:
    id: str
    title: str
    text: str


class BM25:
    def __init__(self, docs: list[Doc], k1: float = 1.4, b: float = 0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.tfs = [Counter(tokenize(d.title + " " + d.text)) for d in docs]
        self.lens = [sum(tf.values()) for tf in self.tfs]
        self.avg = (sum(self.lens) / len(self.lens)) if docs else 0.0
        df = Counter(t for tf in self.tfs for t in tf)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def search(self, query: str, k: int = 3) -> list[tuple[Doc, float]]:
        q = tokenize(query)
        scored = []
        for i, tf in enumerate(self.tfs):
            s = 0.0
            for t in q:
                if t in tf:
                    f = tf[t]
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg))
            if s > 0:
                scored.append((self.docs[i], round(s, 3)))
        scored.sort(key=lambda x: -x[1])
        return scored[:k]


def load_runbooks(directory: Path = RUNBOOK_DIR) -> list[Doc]:
    docs = []
    for p in sorted(directory.glob("*.md")):
        text = p.read_text()
        title = text.splitlines()[0].lstrip("# ").strip()
        docs.append(Doc(id=p.stem, title=title, text=text))
    return docs


# ---------- meaning-based search, fused with the keyword search ----------

def gemini_embed(text: str, task: str = "RETRIEVAL_QUERY", timeout: float = 3.0) -> list[float]:
    import httpx

    r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{EMBED_MODEL}:embedContent",
                   headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=timeout,
                   json={"content": {"parts": [{"text": text[:4000]}]}, "taskType": task, "outputDimensionality": EMBED_DIM})
    r.raise_for_status()
    return r.json()["embedding"]["values"]


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class Hybrid:
    """BM25 plus embedding similarity, merged with reciprocal rank fusion.

    Keyword search misses a runbook when the alert uses different words ("pods keep dying" vs "OOMKilled").
    Embeddings catch that; BM25 catches exact error strings. Document vectors are precomputed and shipped
    (scripts/build_embeddings.py), so a search costs one small embedding call for the query. If that call fails
    or is slow, the search silently falls back to keywords and stays off the embedder for a minute.
    """

    def __init__(self, bm25: BM25, vectors: dict[str, list[float]], embed: Callable[[str], list[float]] | None):
        self.bm25, self.vectors, self.embed = bm25, vectors, embed
        self.docs = bm25.docs
        self._cache: dict[str, list[float]] = {}
        self._off_until = 0.0
        self._lock = threading.Lock()
        self.last_mode = "keyword"

    def _query_vector(self, query: str) -> list[float] | None:
        if not self.embed or not self.vectors or time.monotonic() < self._off_until:
            return None
        with self._lock:
            if query in self._cache:
                return self._cache[query]
        try:
            v = self.embed(query)
        except Exception:  # network, quota, bad key: keyword search still works
            self._off_until = time.monotonic() + 60
            return None
        with self._lock:
            self._cache[query] = v
            if len(self._cache) > 500:
                self._cache.pop(next(iter(self._cache)))
        return v

    def search(self, query: str, k: int = 3) -> list[tuple[Doc, float]]:
        kw = self.bm25.search(query, k=max(k, 6))
        qv = self._query_vector(query)
        if qv is None:
            self.last_mode = "keyword"
            return kw[:k]
        self.last_mode = "hybrid"
        sem = sorted(((d, _cos(qv, self.vectors[d.id])) for d in self.docs if d.id in self.vectors), key=lambda x: -x[1])
        sem = [(d, s) for d, s in sem[:6] if s > 0.45]  # ignore weak semantic matches
        fused: dict[str, float] = {}
        by_id = {d.id: d for d in self.docs}
        for ranked in (kw, sem):
            for rank, (d, _) in enumerate(ranked):
                fused[d.id] = fused.get(d.id, 0.0) + 1.0 / (60 + rank + 1)
        out = sorted(fused.items(), key=lambda x: -x[1])[:k]
        return [(by_id[i], round(s * 100, 3)) for i, s in out]


def runbook_index(docs: list[Doc], embed: Callable[[str], list[float]] | None = None) -> BM25 | Hybrid:
    """Hybrid when vectors are shipped and an embedder is available, plain BM25 otherwise."""
    bm25 = BM25(docs)
    if embed is None and os.environ.get("GEMINI_API_KEY") and os.environ.get("EMBEDDINGS", "1") != "0":
        embed = gemini_embed
    if embed is None or not VECTORS.exists():
        return bm25
    data = json.loads(VECTORS.read_text())
    if data.get("model") != EMBED_MODEL:
        return bm25
    return Hybrid(bm25, data["vectors"], embed)
