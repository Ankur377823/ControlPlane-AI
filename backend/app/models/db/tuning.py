"""
Closed-loop threshold auto-tuning driven by Human-in-the-Loop reviewer decisions.

Every vector-space finding names the threat archetype that fired. When a reviewer
rejects such a finding as a false positive, that archetype's similarity threshold is
nudged up (less sensitive). When a reviewer confirms it, the threshold is nudged down
(more sensitive). Adjustments are stored as a bounded delta per archetype, so the
taxonomy file stays the source of truth for the base value and tuning can never drift
far enough to switch a detector off.

The vector engine holds the deltas in memory; this module persists them and pushes a
fresh copy into the engine after each change and at startup.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from .connection import get_conn, _now

logger = logging.getLogger("controlplane.tuning")

FALSE_POSITIVE_STEP = 0.01    # raise threshold: fewer alerts for this archetype
TRUE_POSITIVE_STEP = -0.005   # lower threshold: confirmed threats tighten detection
MAX_DELTA = 0.10
MIN_DELTA = -0.03

_VECTOR_FINDING_PREFIX = "VECTOR_THREAT_"

_CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS threshold_adjustments (
        category TEXT PRIMARY KEY,
        delta REAL NOT NULL DEFAULT 0,
        false_positives INTEGER NOT NULL DEFAULT 0,
        true_positives INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
"""


def _vector_categories(risk_findings: List[Dict[str, Any]]) -> List[str]:
    """Threat archetypes named by the vector-space findings on an interception."""
    categories: List[str] = []
    for finding in risk_findings or []:
        ftype = str(finding.get("type", ""))
        if ftype.startswith(_VECTOR_FINDING_PREFIX):
            cat = ftype[len(_VECTOR_FINDING_PREFIX):]
            if cat and cat not in categories:
                categories.append(cat)
    return categories


def _push_to_engine(adjustments: Dict[str, float]) -> None:
    from ...connector.evaluators.universal_vector_engine import set_threshold_adjustments

    set_threshold_adjustments(adjustments)


def load_threshold_adjustments() -> Dict[str, float]:
    """Reads the persisted per-archetype deltas."""
    with get_conn() as conn:
        conn.execute(_CREATE_TABLE_SQL)
        rows = conn.execute("SELECT category, delta FROM threshold_adjustments").fetchall()
        return {r["category"]: float(r["delta"]) for r in rows}


def sync_threshold_adjustments() -> Dict[str, float]:
    """Loads persisted deltas into the vector engine. Called at application startup."""
    adjustments = load_threshold_adjustments()
    _push_to_engine(adjustments)
    return adjustments


def list_threshold_adjustments() -> List[Dict[str, Any]]:
    """Tuning state per archetype, with the base and effective thresholds."""
    from ...connector.evaluators.universal_vector_engine import load_threat_taxonomies

    with get_conn() as conn:
        conn.execute(_CREATE_TABLE_SQL)
        rows = conn.execute("SELECT * FROM threshold_adjustments").fetchall()
    stored = {r["category"]: dict(r) for r in rows}

    result = []
    for cat_id, meta in load_threat_taxonomies().items():
        row = stored.get(cat_id, {})
        base = float(meta.get("threshold", 0.20))
        delta = float(row.get("delta", 0.0))
        result.append({
            "category": cat_id,
            "label": meta.get("label", cat_id),
            "base_threshold": base,
            "delta": round(delta, 4),
            "effective_threshold": round(max(0.01, base + delta), 4),
            "false_positives": int(row.get("false_positives", 0)),
            "true_positives": int(row.get("true_positives", 0)),
            "updated_at": row.get("updated_at"),
        })
    return result


def apply_review_outcome(interception_id: str, outcome: str) -> List[Dict[str, Any]]:
    """
    Tunes thresholds from one reviewed finding.

    outcome: "false_positive" or "true_positive". Anything else is a no-op.
    Returns one entry per archetype whose threshold was adjusted.
    """
    if outcome not in ("false_positive", "true_positive"):
        return []

    step = FALSE_POSITIVE_STEP if outcome == "false_positive" else TRUE_POSITIVE_STEP
    counter = "false_positives" if outcome == "false_positive" else "true_positives"
    applied: List[Dict[str, Any]] = []

    with get_conn() as conn:
        conn.execute(_CREATE_TABLE_SQL)
        row = conn.execute(
            "SELECT risk_findings_json FROM interceptions WHERE id = ?", (interception_id,)
        ).fetchone()
        if not row:
            return []
        try:
            findings = json.loads(row["risk_findings_json"] or "[]")
        except (ValueError, TypeError):
            findings = []

        now = _now()
        for category in _vector_categories(findings):
            existing = conn.execute(
                "SELECT delta FROM threshold_adjustments WHERE category = ?", (category,)
            ).fetchone()
            old_delta = float(existing["delta"]) if existing else 0.0
            new_delta = round(max(MIN_DELTA, min(MAX_DELTA, old_delta + step)), 4)

            if existing:
                conn.execute(
                    f"UPDATE threshold_adjustments SET delta = ?, {counter} = {counter} + 1, updated_at = ? WHERE category = ?",
                    (new_delta, now, category),
                )
            else:
                conn.execute(
                    f"INSERT INTO threshold_adjustments (category, delta, {counter}, updated_at) VALUES (?, ?, 1, ?)",
                    (category, new_delta, now),
                )
            applied.append({
                "category": category,
                "outcome": outcome,
                "previous_delta": old_delta,
                "new_delta": new_delta,
            })

        all_rows = conn.execute("SELECT category, delta FROM threshold_adjustments").fetchall()
        adjustments = {r["category"]: float(r["delta"]) for r in all_rows}

    if applied:
        _push_to_engine(adjustments)
        logger.info("Auto-tuned thresholds from review of %s: %s", interception_id, applied)
    return applied
