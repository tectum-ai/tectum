"""Divergence analysis: pure functions over answers, claims and vectors.

Nothing here calls a model or a database. Given the answers and their vectors it
produces the numbers the module stores: pairwise similarity, per-model drift from
the group centroid, and the claim table (claims clustered across models, each
labelled by who made it).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

LABELS = ("consensus", "majority", "contested", "solo")

_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_STOP = frozenset(
    "a an and are as at be been but by can could did do does for from had has have how i if in "
    "into is it its of on or our so than that the their them then there these they this to was "
    "we were what when where which who whom why will with would you your".split())
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)


# ── vectors ──────────────────────────────────────────────────────────────────


def normalise(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm > 0 else list(vector)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b)) / (na * nb)))


def lexical_vector(text: str, dims: int = 512) -> list[float]:
    """Fallback when no embedding model answers: content words hashed into buckets.
    It sees shared wording, not shared meaning, and results made with it say so."""
    vector = [0.0] * dims
    for word in _WORD.findall(text.lower()):
        if word not in _STOP and len(word) > 1:
            vector[int(hashlib.sha256(word.encode()).hexdigest()[:8], 16) % dims] += 1.0
    if not any(vector):
        vector[0] = 1.0
    return normalise(vector)


def centroid(vectors: Sequence[Sequence[float]]) -> list[float]:
    unit = [normalise(v) for v in vectors]
    return [sum(col) / len(unit) for col in zip(*unit)] if unit else []


# ── answers: similarity and drift ────────────────────────────────────────────


def similarity_matrix(models: Sequence[str], vectors: Sequence[Sequence[float]]
                      ) -> dict[tuple[str, str], float]:
    """Similarity for every pair, keyed (a, b) with a < b."""
    out: dict[tuple[str, str], float] = {}
    for i in range(len(models)):
        for j in range(i + 1, len(models)):
            a, b = sorted((models[i], models[j]))
            out[(a, b)] = round(cosine(vectors[i], vectors[j]), 4)
    return out


def mean_agreement(similarities: dict[tuple[str, str], float]) -> float | None:
    return round(sum(similarities.values()) / len(similarities), 4) if similarities else None


def drift_from_centroid(models: Sequence[str], vectors: Sequence[Sequence[float]]
                        ) -> dict[str, float]:
    """How far each answer sits from the middle of the group: 1 - cosine(answer, centroid).
    0 when there is only one answer (there is no group to drift from)."""
    if len(models) < 2:
        return {m: 0.0 for m in models}
    middle = centroid(vectors)
    return {m: round(max(0.0, 1.0 - cosine(v, middle)), 4) for m, v in zip(models, vectors)}


def mean_similarity_to_others(model: str, similarities: dict[tuple[str, str], float]
                              ) -> float | None:
    values = [s for pair, s in similarities.items() if model in pair]
    return round(sum(values) / len(values), 4) if values else None


# ── claims ───────────────────────────────────────────────────────────────────


def _tidy(claim: Any, max_chars: int = 400) -> str:
    return " ".join(str(claim).split())[:max_chars].strip() if isinstance(claim, str) else ""


def parse_claims(raw: str, limit: int) -> list[str]:
    """Claims from a model's reply: a JSON array of strings, or {"claims": [...]}.
    Raises ValueError when the reply is neither."""
    text = _FENCE.sub("", raw).strip()
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start < 0:
        raise ValueError("no JSON in reply")
    data, _ = json.JSONDecoder().raw_decode(text[start:])
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list):
        raise ValueError("reply is not a list of claims")
    out: list[str] = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("claim") or item.get("text")
        claim = _tidy(item)
        if claim and claim.lower() not in {c.lower() for c in out}:
            out.append(claim)
    return out[:limit]


def sentence_claims(answer: str, limit: int) -> list[str]:
    """Fallback when no model can extract claims: one claim per sentence or bullet."""
    out: list[str] = []
    for line in answer.splitlines():
        line = _BULLET.sub("", line).strip().strip("*#").strip()
        for sentence in _SENTENCE.split(line):
            claim = _tidy(sentence)
            if len(claim) >= 12 and not claim.endswith((":", "?")) and claim not in out:
                out.append(claim)
    return out[:limit]


def parse_pairs(raw: str, count: int) -> set[frozenset[int]]:
    """Contradicting claim pairs from the judge: [[1, 3], ...] with 1-based numbers.
    Raises ValueError when the reply cannot be read."""
    text = _FENCE.sub("", raw).strip()
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start < 0:
        raise ValueError("no JSON in reply")
    data, _ = json.JSONDecoder().raw_decode(text[start:])
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    if not isinstance(data, list):
        raise ValueError("reply is not a list of pairs")
    pairs: set[frozenset[int]] = set()
    for item in data:
        if (isinstance(item, (list, tuple)) and len(item) == 2
                and all(isinstance(x, int) and not isinstance(x, bool) for x in item)):
            a, b = item[0] - 1, item[1] - 1
            if a != b and 0 <= a < count and 0 <= b < count:
                pairs.add(frozenset((a, b)))
    return pairs


@dataclass
class Cluster:
    index: int
    mentions: list[tuple[str, str]] = field(default_factory=list)   # (model, claim as worded)
    vectors: list[list[float]] = field(default_factory=list)
    label: str = "solo"
    contradicts: list[int] = field(default_factory=list)

    @property
    def models(self) -> list[str]:
        return sorted({m for m, _ in self.mentions})

    @property
    def representative(self) -> str:
        """The wording closest to the middle of the cluster."""
        middle = centroid(self.vectors)
        best = max(range(len(self.mentions)), key=lambda i: cosine(self.vectors[i], middle))
        return self.mentions[best][1]


def cluster_claims(mentions: Sequence[tuple[str, str]], vectors: Sequence[Sequence[float]],
                   threshold: float) -> list[Cluster]:
    """Group claims that say the same thing, whoever said them. Greedy: each claim joins
    the cluster whose centroid it is closest to, if that is at least ``threshold``."""
    clusters: list[Cluster] = []
    for (model, claim), vector in zip(mentions, vectors):
        unit = normalise(vector)
        best, best_sim = None, threshold
        for cluster in clusters:
            sim = cosine(unit, centroid(cluster.vectors))
            if sim >= best_sim:
                best, best_sim = cluster, sim
        if best is None:
            best = Cluster(index=len(clusters))
            clusters.append(best)
        best.mentions.append((model, claim))
        best.vectors.append(unit)
    return clusters


def label_clusters(clusters: Iterable[Cluster], answered: int,
                   contradictions: set[frozenset[int]] = frozenset()) -> None:
    """Label each claim by who backs it, in place.

    contested  another claim in this run contradicts it, or it is backed by two or
               more models that are not a majority (the models are split)
    consensus  every model that answered made it (needs at least two models)
    majority   more than half made it
    solo       exactly one model made it
    """
    clusters = list(clusters)
    for cluster in clusters:
        cluster.contradicts = sorted(
            next(iter(pair - {cluster.index})) for pair in contradictions if cluster.index in pair
        )
        support = len(cluster.models)
        if cluster.contradicts:
            cluster.label = "contested"
        elif answered >= 2 and support == answered:
            cluster.label = "consensus"
        elif support * 2 > answered and support >= 2:
            cluster.label = "majority"
        elif support == 1:
            cluster.label = "solo"
        else:
            cluster.label = "contested"


def per_model_counts(clusters: Sequence[Cluster], models: Sequence[str]) -> dict[str, dict[str, int]]:
    out = {m: {"total_claims": 0, "solo_claims": 0, "contested_claims": 0} for m in models}
    for cluster in clusters:
        for model in cluster.models:
            if model in out:
                out[model]["total_claims"] += 1
                if cluster.label == "solo":
                    out[model]["solo_claims"] += 1
                elif cluster.label == "contested":
                    out[model]["contested_claims"] += 1
    return out


def topic_of(question: str, limit: int = 3) -> str:
    """A short, stable topic key for grouping runs: the first few content words."""
    words: list[str] = []
    for word in _WORD.findall(question.lower()):
        if word not in _STOP and len(word) > 2 and word not in words:
            words.append(word)
    return " ".join(sorted(words[:limit]))
