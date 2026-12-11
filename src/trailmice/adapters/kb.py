"""Knowledge base: TrailMice services and case studies, with a small BM25 keyword search."""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from trailmice.adapters.faults import Faults

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an and are as at be but by for from has have i in is it its of on or our that the their them this to "
    "was we were with you your us my me".split()
)


def _stem(t: str) -> str:
    """Tiny plural folding so 'audits' matches 'audit' and 'backups' matches 'backup'."""
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
        return t[:-1]
    return t


def tokenize(text: str) -> list[str]:
    return [_stem(t) for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class BM25:
    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = [tokenize(d) for d in docs]
        self.k1, self.b = k1, b
        self.avgdl = sum(len(d) for d in self.docs) / max(len(self.docs), 1)
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = [Counter(d) for d in self.docs]

    def scores(self, query: str) -> list[float]:
        q = tokenize(query)
        out = []
        for tf, doc in zip(self.tf, self.docs):
            s = 0.0
            for t in q:
                if t not in tf:
                    continue
                f = tf[t]
                s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(doc) / self.avgdl))
            out.append(s)
        return out


def _front_matter(text: str) -> tuple[dict[str, Any], str]:
    if text.startswith("---"):
        _, fm, body = text.split("---", 2)
        return yaml.safe_load(fm), body.strip()
    return {}, text


class KnowledgeBase:
    def __init__(self, kb_dir: Path, faults: Faults | None = None) -> None:
        self.faults = faults or Faults()
        self.services: list[dict[str, Any]] = yaml.safe_load(
            (kb_dir / "services.yaml").read_text(encoding="utf-8")
        )["services"]
        self.case_studies: list[dict[str, Any]] = []
        for p in sorted((kb_dir / "case_studies").glob("*.md")):
            meta, body = _front_matter(p.read_text(encoding="utf-8"))
            self.case_studies.append({**meta, "text": body})
        self._svc_index = BM25(
            [
                " ".join([s["name"], s["description"], " ".join(s.get("fits_for", [])), " ".join(s.get("keywords", []))])
                for s in self.services
            ]
        )
        self._cs_index = BM25(
            [" ".join([c.get("title", ""), c.get("industry", ""), c["text"]]) for c in self.case_studies]
        )

    def service(self, code: str) -> dict[str, Any] | None:
        return next((s for s in self.services if s["code"] == code), None)

    def case_study(self, cs_id: str) -> dict[str, Any] | None:
        return next((c for c in self.case_studies if c["id"] == cs_id), None)

    def search_services(self, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        if self.faults.check("kb.search_services"):
            return []
        return self._top(self._svc_index.scores(query), self.services, top_k)

    def search_case_studies(self, query: str, top_k: int = 2) -> list[dict[str, Any]]:
        if self.faults.check("kb.search_case_studies"):
            return []
        return self._top(self._cs_index.scores(query), self.case_studies, top_k)

    @staticmethod
    def _top(scores: list[float], items: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
        ranked = sorted(zip(scores, range(len(items))), key=lambda x: -x[0])
        return [dict(items[i], score=round(s, 3)) for s, i in ranked[:k] if s > 0]
