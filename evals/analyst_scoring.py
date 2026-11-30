"""Scoring helpers for the analyst evaluation (pure functions, no I/O)."""

from __future__ import annotations

import itertools
import statistics
from typing import Any, Iterable, Sequence

MAX_PROJECTION_WIDTH = 6


def _cell(value: Any) -> Any:
    if value is None:
        return "<null>"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    try:  # numeric strings such as "12.50"
        return round(float(str(value).replace(",", "")), 2)
    except ValueError:
        return str(value).strip().lower()


def normalise(rows: Iterable[Sequence[Any]]) -> list[tuple]:
    return sorted((tuple(_cell(c) for c in row) for row in rows), key=repr)


def _projections(rows: Sequence[Sequence[Any]], width: int):
    model_width = len(rows[0])
    if model_width == width:
        yield rows
        return
    if model_width > MAX_PROJECTION_WIDTH:
        return
    for indexes in itertools.permutations(range(model_width), width):
        yield [[row[i] for i in indexes] for row in rows]


def results_match(
    gold_rows: Sequence[Sequence[Any]],
    model_rows: Sequence[Sequence[Any]],
    *,
    topk: bool = False,
) -> bool:
    """Execution accuracy: same rows (any order), allowing extra or reordered columns.

    With ``topk`` the gold is a single "which X is highest" row; the model may
    return a longer ranked list as long as its first row is the gold row.
    """
    if not gold_rows:
        return not model_rows
    if not model_rows:
        return False
    width = len(gold_rows[0])
    if len(model_rows[0]) < width:
        return False
    expected = normalise(gold_rows)
    for projected in _projections(model_rows, width):
        if topk and len(gold_rows) == 1:
            if normalise(projected[:1]) == expected:
                return True
        elif normalise(projected) == expected:
            return True
    return False


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1))))
    return float(ordered[index])


def summarise(records: Sequence[dict]) -> dict:
    """Accuracy, latency and effort for one condition."""
    total = len(records)
    correct = sum(1 for r in records if r["correct"])
    latencies = [r["latency_ms"] for r in records]
    return {
        "questions": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "latency_p50_ms": int(statistics.median(latencies)) if latencies else 0,
        "latency_p95_ms": int(percentile(latencies, 95)),
        "avg_llm_calls": round(sum(r["llm_calls"] for r in records) / total, 2) if total else 0.0,
        "avg_tokens": round(sum(r["tokens"] for r in records) / total) if total else 0,
    }
