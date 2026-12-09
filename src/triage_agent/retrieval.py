"""Tiny BM25 search, written out so it is easy to inspect. Used for runbooks and past incidents."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

RUNBOOK_DIR = Path(__file__).parent / "knowledge" / "runbooks"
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
