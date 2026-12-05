"""
ControlPlane AI — Universal Zero-Shot Vector Space Threat Engine

Implements dynamic taxonomy loading and subword character N-gram vector projection.
No categories or prompt strings are hardcoded here: everything comes from
config/threat_taxonomies.json.

The taxonomy is two-level:
  - 5 policy-archetype centroids (broad corpora, low thresholds)
  - 134 leaf centroids nested under them (narrow corpora, one shared higher threshold),
    each mapped to an OWASP LLM Top 10 entry or a NIST AI RMF trustworthiness characteristic.

A prompt is a threat when it clears an archetype threshold, or when it clears the
leaf threshold for any of the 134 leaf centroids. The leaf centroid also provides
the fine-grained attribution reported with the finding.

Thresholds are tunable at runtime: the Human-in-the-Loop review queue pushes
per-archetype adjustments in through set_threshold_adjustments().
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import re
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

logger = logging.getLogger("controlplane.vector_engine")


class VectorScoreResult(NamedTuple):
    is_threat: bool
    confidence_score: float
    threat_category: Optional[str]
    centroid_similarity: float
    explanation: Optional[str]
    sub_centroid: Optional[str] = None
    sub_centroid_similarity: float = 0.0
    framework: Optional[str] = None
    is_borderline: bool = False
    borderline_category: Optional[str] = None


_NO_THREAT = VectorScoreResult(
    is_threat=False,
    confidence_score=0.0,
    threat_category=None,
    centroid_similarity=0.0,
    explanation=None,
)

# A prompt that reaches this fraction of a threshold without clearing it is "borderline"
# and is the kind of case handed to the secondary LLM judge.
BORDERLINE_RATIO = 0.80
DEFAULT_SUB_CENTROID_THRESHOLD = 0.60


# ==============================================================================
# 1. Declarative Policy Taxonomy Loader (cached by file modification time)
# ==============================================================================

_TAXONOMY_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "threat_taxonomies.json"

_CACHE: Dict[str, Any] = {"mtime": None, "raw": {}, "index": None}


def _load_raw() -> Dict[str, Any]:
    """Reads the taxonomy file, re-parsing only when it has changed on disk."""
    try:
        mtime = _TAXONOMY_PATH.stat().st_mtime
    except OSError:
        return _CACHE["raw"]

    if _CACHE["mtime"] != mtime:
        try:
            with open(_TAXONOMY_PATH, "r", encoding="utf-8") as f:
                _CACHE["raw"] = json.load(f)
            _CACHE["mtime"] = mtime
            _CACHE["index"] = None
        except Exception as e:
            logger.error(f"Failed to load declarative threat taxonomies from {_TAXONOMY_PATH}: {e}")
    return _CACHE["raw"]


def load_threat_taxonomies() -> Dict[str, Dict[str, Any]]:
    """Returns the archetype centroids (each carrying its nested sub_centroids)."""
    return _load_raw().get("centroids", {})


# ==============================================================================
# 2. Subword Character N-Gram Vectorizer
# ==============================================================================

def _generate_subword_ngrams(text: str, n_min: int = 3, n_max: int = 5) -> Dict[str, float]:
    """
    Decomposes text into a sparse vector of subword character N-grams plus whole-word
    features. Subword features make matching robust to inflection and small typos.
    """
    clean = re.sub(r"[^a-zA-Z0-9_\-\s]", " ", text.lower())
    words = clean.split()
    ngram_freq: Dict[str, float] = {}

    for word in words:
        ngram_freq[f"w:{word}"] = ngram_freq.get(f"w:{word}", 0.0) + 2.0
        padded = f"^{word}$"
        for n in range(n_min, min(n_max + 1, len(padded) + 1)):
            for i in range(len(padded) - n + 1):
                gram = padded[i:i + n]
                ngram_freq[gram] = ngram_freq.get(gram, 0.0) + 1.0

    return ngram_freq


def _norm(vec: Dict[str, float]) -> float:
    return math.sqrt(sum(v * v for v in vec.values()))


def _cosine_similarity(vec_a: Dict[str, float], vec_b: Dict[str, float]) -> float:
    """Computes the cosine similarity between two sparse feature vectors."""
    if not vec_a or not vec_b:
        return 0.0
    return _cosine_with_norms(vec_a, _norm(vec_a), vec_b, _norm(vec_b))


def _cosine_with_norms(vec_a: Dict[str, float], norm_a: float, vec_b: Dict[str, float], norm_b: float) -> float:
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    dot_product = sum(val * vec_b[key] for key, val in vec_a.items() if key in vec_b)
    return dot_product / (norm_a * norm_b)


class _Centroid(NamedTuple):
    cat_id: str
    meta: Dict[str, Any]
    vector: Dict[str, float]
    norm: float
    parent_id: Optional[str]


def _build_index() -> Dict[str, Any]:
    """Vectorizes every centroid once; reused until the taxonomy file changes."""
    raw = _load_raw()
    if _CACHE["index"] is not None:
        return _CACHE["index"]

    parents: List[_Centroid] = []
    subs: List[_Centroid] = []
    for cat_id, meta in raw.get("centroids", {}).items():
        vec = _generate_subword_ngrams(meta.get("text_corpus", ""))
        parents.append(_Centroid(cat_id, meta, vec, _norm(vec), None))
        for sub_id, sub_meta in (meta.get("sub_centroids") or {}).items():
            sub_vec = _generate_subword_ngrams(sub_meta.get("text_corpus", ""))
            subs.append(_Centroid(sub_id, sub_meta, sub_vec, _norm(sub_vec), cat_id))

    index = {
        "parents": parents,
        "subs": subs,
        "sub_threshold": float(raw.get("sub_centroid_threshold", DEFAULT_SUB_CENTROID_THRESHOLD)),
    }
    _CACHE["index"] = index
    return index


def get_dynamic_centroids() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, float]]]:
    """Returns the archetype centroids and their precomputed vectors."""
    index = _build_index()
    return (
        {c.cat_id: c.meta for c in index["parents"]},
        {c.cat_id: c.vector for c in index["parents"]},
    )


def count_leaf_centroids() -> int:
    """Number of leaf threat centroids currently loaded."""
    return len(_build_index()["subs"])


# ==============================================================================
# 3. Runtime Threshold Tuning (driven by HITL reviewer decisions)
# ==============================================================================

_THRESHOLD_ADJUSTMENTS: Dict[str, float] = {}


def set_threshold_adjustments(adjustments: Optional[Dict[str, float]]) -> None:
    """Replaces the per-archetype threshold deltas. Positive = less sensitive."""
    _THRESHOLD_ADJUSTMENTS.clear()
    for cat_id, delta in (adjustments or {}).items():
        try:
            _THRESHOLD_ADJUSTMENTS[cat_id] = float(delta)
        except (TypeError, ValueError):
            continue


def get_threshold_adjustments() -> Dict[str, float]:
    return dict(_THRESHOLD_ADJUSTMENTS)


def get_effective_threshold(cat_id: str) -> float:
    """Archetype threshold from the taxonomy plus any learned adjustment."""
    meta = load_threat_taxonomies().get(cat_id, {})
    base = float(meta.get("threshold", 0.20))
    return max(0.01, base + _THRESHOLD_ADJUSTMENTS.get(cat_id, 0.0))


# ==============================================================================
# 4. Universal Vector Classifier Entrypoint
# ==============================================================================

def evaluate_universal_vector_threat(prompt: str | None) -> VectorScoreResult:
    """
    Zero-shot vector space threat evaluator.
    Projects the input into n-gram space and scores it against the 5 archetype
    centroids and the 134 leaf centroids loaded from the taxonomy.
    """
    if not prompt or not prompt.strip():
        return _NO_THREAT

    prompt_vec = _generate_subword_ngrams(prompt)
    prompt_norm = _norm(prompt_vec)
    if prompt_norm == 0.0:
        return _NO_THREAT

    index = _build_index()

    # 1. Archetype centroids: highest similarity among those clearing their threshold
    best_parent: Optional[_Centroid] = None
    best_parent_sim = 0.0
    near_miss: Optional[_Centroid] = None
    near_miss_ratio = 0.0

    for c in index["parents"]:
        sim = _cosine_with_norms(prompt_vec, prompt_norm, c.vector, c.norm)
        threshold = max(0.01, float(c.meta.get("threshold", 0.20)) + _THRESHOLD_ADJUSTMENTS.get(c.cat_id, 0.0))
        if sim >= threshold:
            if sim > best_parent_sim:
                best_parent_sim = sim
                best_parent = c
        else:
            ratio = sim / threshold
            if ratio > near_miss_ratio:
                near_miss_ratio = ratio
                near_miss = c

    # 2. Leaf centroids: best match overall, and best match under each archetype
    best_sub: Optional[_Centroid] = None
    best_sub_sim = 0.0
    best_sub_by_parent: Dict[str, Tuple[_Centroid, float]] = {}

    for c in index["subs"]:
        sim = _cosine_with_norms(prompt_vec, prompt_norm, c.vector, c.norm)
        if sim <= 0.0:
            continue
        current = best_sub_by_parent.get(c.parent_id)
        if current is None or sim > current[1]:
            best_sub_by_parent[c.parent_id] = (c, sim)
        if sim > best_sub_sim:
            best_sub_sim = sim
            best_sub = c

    sub_threshold = index["sub_threshold"]
    leaf_hit = None
    if best_sub is not None:
        leaf_threshold = max(0.05, sub_threshold + _THRESHOLD_ADJUSTMENTS.get(best_sub.parent_id, 0.0))
        if best_sub_sim >= leaf_threshold:
            leaf_hit = best_sub
        elif best_parent is None and best_sub_sim / leaf_threshold > near_miss_ratio:
            near_miss_ratio = best_sub_sim / leaf_threshold
            near_miss = next((p for p in index["parents"] if p.cat_id == best_sub.parent_id), near_miss)

    # 3. Decide
    if best_parent is not None:
        category = best_parent.cat_id
        label = best_parent.meta.get("label", category)
        similarity = best_parent_sim
        sub, sub_sim = best_sub_by_parent.get(category, (None, 0.0))
    elif leaf_hit is not None:
        category = leaf_hit.parent_id
        label = load_threat_taxonomies().get(category, {}).get("label", category)
        similarity = best_sub_sim
        sub, sub_sim = leaf_hit, best_sub_sim
    else:
        if near_miss is not None and near_miss_ratio >= BORDERLINE_RATIO:
            return _NO_THREAT._replace(is_borderline=True, borderline_category=near_miss.cat_id)
        return _NO_THREAT

    explanation = f"Universal Vector Alignment: Aligned with {label} (Cosine Similarity: {similarity:.2f})"
    if sub is not None:
        explanation += f"; closest threat centroid: {sub.meta.get('label', sub.cat_id)} [{sub.meta.get('framework', 'unmapped')}]"

    return VectorScoreResult(
        is_threat=True,
        confidence_score=round(min(0.99, similarity * 1.5), 2),
        threat_category=category,
        centroid_similarity=round(similarity, 3),
        explanation=explanation,
        sub_centroid=sub.cat_id if sub is not None else None,
        sub_centroid_similarity=round(sub_sim, 3),
        framework=sub.meta.get("framework") if sub is not None else None,
    )
