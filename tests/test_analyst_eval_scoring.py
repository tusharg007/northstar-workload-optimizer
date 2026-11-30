"""Execution-accuracy scoring used by the analyst evaluation."""

from __future__ import annotations

from decimal import Decimal

from evals.analyst_scoring import normalise, percentile, results_match, summarise


def test_numbers_compare_after_rounding_and_ignore_decimal_types():
    assert results_match([[Decimal("106735.51")]], [[106735.5100001]])
    assert not results_match([[106735.51]], [[106735.99]])


def test_row_order_does_not_matter_for_grouped_results():
    gold = [["Sales", 3], ["HR", 1]]
    assert results_match(gold, [["HR", 1], ["Sales", 3]])
    assert not results_match(gold, [["HR", 1]])


def test_extra_or_reordered_columns_are_tolerated():
    gold = [["Sales", 3]]
    assert results_match(gold, [[3, "Sales", "extra"]])
    assert not results_match(gold, [["Sales"]])  # too few columns


def test_top_one_accepts_a_longer_ranked_list_when_the_first_row_is_right():
    gold = [["Travel", 222203.75]]
    ranked = [["Travel", 222203.75], ["Training", 42984.07]]
    assert results_match(gold, ranked, topk=True)
    assert not results_match(gold, ranked, topk=False)
    assert not results_match(gold, [["Training", 42984.07], ["Travel", 222203.75]], topk=True)


def test_empty_results_match_only_empty_results():
    assert results_match([], [])
    assert not results_match([[1]], [])
    assert not results_match([], [[1]])


def test_string_comparison_is_case_and_space_insensitive():
    assert normalise([[" Sales "]]) == normalise([["sales"]])


def test_summary_reports_accuracy_and_tail_latency():
    records = [
        {"correct": True, "latency_ms": 1000, "llm_calls": 2, "tokens": 1500},
        {"correct": False, "latency_ms": 3000, "llm_calls": 3, "tokens": 2500},
        {"correct": True, "latency_ms": 2000, "llm_calls": 2, "tokens": 2000},
    ]
    summary = summarise(records)
    assert summary["correct"] == 2 and summary["accuracy"] == 0.6667
    assert summary["latency_p50_ms"] == 2000 and summary["latency_p95_ms"] == 3000
    assert percentile([], 95) == 0.0
