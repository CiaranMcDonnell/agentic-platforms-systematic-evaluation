"""Tests for auto-derived rubric scores."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from desmet.harness.auto_rubric import (
    compute_auto_rubric_scores,
    score_error_recovery,
    score_tool_integration,
    score_trace_quality,
)
from desmet.harness.trace import AgentTrace, ToolCall


def _make_trace(tool_calls: list[ToolCall] | None = None) -> AgentTrace:
    # AgentTrace has no stage_name field; all fields have defaults.
    t = AgentTrace(
        start_time=datetime.now(timezone.utc),
    )
    t.tool_calls = tool_calls or []
    t.total_llm_duration_ms = 1000.0
    return t


def _tc(name: str, ok: bool = True, dur: float | None = 100.0) -> ToolCall:
    # ToolCall field order: tool_name, arguments, result, timestamp, duration_ms, success
    return ToolCall(
        tool_name=name,
        arguments={},
        result="",
        timestamp=datetime.now(timezone.utc),
        duration_ms=dur,
        success=ok,
    )


class TestToolIntegration:
    def test_no_failures_no_redundancy_scores_full(self):
        assert score_tool_integration({"tool_failure_rate": 0.0, "redundant_tool_call_rate": 0.0}) == 3.0

    def test_half_fail_half_redundant(self):
        fm = {"tool_failure_rate": 0.5, "redundant_tool_call_rate": 0.5}
        score = score_tool_integration(fm)
        # 0.5*0.7 + 0.5*0.3 = 0.5 ; *3 = 1.5
        assert score == pytest.approx(1.5, abs=0.01)

    def test_missing_metrics_default_conservatively(self):
        # None/missing → treat as 0 failures (no evidence of problems)
        assert score_tool_integration({}) == 3.0


class TestErrorRecovery:
    def test_failure_scores_zero(self):
        assert score_error_recovery(success=False, framework_metrics={"tool_failure_rate": 0.0}) == 0.0

    def test_success_no_errors_scores_mid(self):
        # Nothing to prove — neutral-high, not full marks.
        assert score_error_recovery(success=True, framework_metrics={"tool_failure_rate": 0.0}) == 2.0

    def test_success_with_errors_scores_full(self):
        assert score_error_recovery(success=True, framework_metrics={"tool_failure_rate": 0.3}) == 3.0

    def test_success_with_missing_metric_treated_as_no_failures(self):
        # Missing key → `or 0.0` path → 2.0 (conservative default).
        assert score_error_recovery(success=True, framework_metrics={}) == 2.0


class TestTraceQuality:
    def test_full_signals_scores_full(self):
        trace = _make_trace([_tc("write_file", dur=12.5), _tc("execute_shell", dur=33.1)])
        fm = {"first_action_latency_ms": 400.0, "framework_overhead_ms": 120.0}
        assert score_trace_quality(trace, fm) == 3.0

    def test_missing_latency_docks_one_third(self):
        trace = _make_trace([_tc("write_file", dur=12.5)])
        fm = {"first_action_latency_ms": None, "framework_overhead_ms": 120.0}
        assert score_trace_quality(trace, fm) == pytest.approx(2.0, abs=0.01)

    def test_tool_call_without_duration_docks(self):
        trace = _make_trace([_tc("write_file", dur=None)])
        fm = {"first_action_latency_ms": 400.0, "framework_overhead_ms": 120.0}
        assert score_trace_quality(trace, fm) == pytest.approx(2.0, abs=0.01)


class TestCompose:
    def test_compose_returns_all_three_dimensions(self):
        trace = _make_trace([_tc("write_file", dur=12.5)])
        fm = {
            "tool_failure_rate": 0.0,
            "redundant_tool_call_rate": 0.0,
            "first_action_latency_ms": 400.0,
            "framework_overhead_ms": 120.0,
        }
        scores = compute_auto_rubric_scores(success=True, framework_metrics=fm, trace=trace)
        assert set(scores) == {"tool_integration", "error_recovery", "trace_quality"}
        for v in scores.values():
            assert 0.0 <= v <= 3.0


class TestRunnerIntegration:
    def test_all_three_dimensions_present_for_successful_run(self):
        trace = _make_trace([_tc("write_file"), _tc("execute_shell")])
        fm = {
            "tool_failure_rate": 0.0,
            "redundant_tool_call_rate": 0.0,
            "first_action_latency_ms": 400.0,
            "framework_overhead_ms": 120.0,
        }
        scores = compute_auto_rubric_scores(success=True, framework_metrics=fm, trace=trace)
        assert set(scores) == {"tool_integration", "error_recovery", "trace_quality"}
        assert scores["tool_integration"] == 3.0
        assert scores["error_recovery"] == 2.0
        assert scores["trace_quality"] == 3.0

    def test_failed_run_zeroes_error_recovery_but_keeps_other_signals(self):
        trace = _make_trace([_tc("write_file", ok=False)])
        fm = {
            "tool_failure_rate": 1.0,
            "redundant_tool_call_rate": 0.0,
            "first_action_latency_ms": 400.0,
            "framework_overhead_ms": 120.0,
        }
        scores = compute_auto_rubric_scores(success=False, framework_metrics=fm, trace=trace)
        assert scores["error_recovery"] == 0.0
        assert scores["tool_integration"] < 1.0  # 0.3 * 3 = 0.9
        assert scores["trace_quality"] == 3.0


# ── Outcome-derived dimensions: pipeline completeness, time efficiency ─────


class TestOutcomeRubric:
    def test_pipeline_completeness_is_share_of_stages_passed(self):
        from desmet.harness.auto_rubric import score_pipeline_completeness

        assert score_pipeline_completeness(4, 4) == 3.0
        assert score_pipeline_completeness(3, 4) == 2.25
        assert score_pipeline_completeness(0, 4) == 0.0
        assert score_pipeline_completeness(5, 4) == 3.0  # clamped
        assert score_pipeline_completeness(0, 0) is None

    def test_budget_component_matches_efficiency_likert_rescaled(self):
        from desmet.harness.auto_rubric import _budget_component

        # Likert component max(1, 5 - 2(r - 1)) on 1-5, rescaled to 0-3.
        for r in (0.4, 1.0, 1.5, 2.0, 2.7, 3.0, 9.0):
            likert = max(1.0, min(5.0, 5.0 - 2.0 * (r - 1.0)))
            assert _budget_component(r) == pytest.approx((likert - 1.0) * 3.0 / 4.0)
        assert _budget_component(0.5) == 3.0
        assert _budget_component(2.0) == 1.5
        assert _budget_component(3.0) == 0.0

    def test_time_efficiency_means_time_and_token_components(self):
        from desmet.harness.auto_rubric import score_time_efficiency

        # 150 s of 300 s -> 3.0; 200k of 100k tokens -> 1.5; mean 2.25
        assert score_time_efficiency(150.0, 200_000, 300.0) == 2.25
        # without a time budget only the token component counts
        assert score_time_efficiency(150.0, 200_000, 0.0) == 1.5
        assert score_time_efficiency(None, None, 300.0) is None

    def test_outcome_scores_for_a_full_and_an_empty_execution(self):
        from desmet.harness.auto_rubric import outcome_rubric_scores

        full = outcome_rubric_scores(
            {"requirements": True, "codegen": True, "testing": True, "deploy": False},
            stages_expected=4, wall_clock_seconds=300.0, tokens_total=100_000,
            time_budget_seconds=300.0,
        )
        assert full == {"pipeline_completeness": 2.25, "time_efficiency": 3.0}
        # Nothing ran: pipeline 0, and no time score (its time measures nothing).
        empty = outcome_rubric_scores({}, 4, 61.0, 0, 300.0)
        assert empty == {"pipeline_completeness": 0.0}

    def test_runner_adds_outcome_scores_without_overwriting(self):
        from types import SimpleNamespace

        from desmet.harness.runner import EvaluationRunner
        from desmet.harness.story import StoryResult

        recorded = []
        stub = SimpleNamespace(metrics=SimpleNamespace(record_story_metrics=lambda p, m: recorded.append(m)))
        result = StoryResult(story_id="US-001", platform_id="p", execution_id="e")
        result.expected_stages = ["requirements", "codegen", "testing", "deploy"]
        result.raw_result = {s: SimpleNamespace(success=True) for s in result.expected_stages}
        result.wall_clock_seconds = 600.0
        result.tokens_input, result.tokens_output = 90_000, 10_000
        result.add_score("pipeline_completeness", 1.0)  # an evaluator's score
        EvaluationRunner._record_story_metrics(stub, "p", SimpleNamespace(time_budget_seconds=300.0), result)

        scores = {s.dimension: s.score for s in result.scores}
        assert scores["pipeline_completeness"] == 1.0  # kept, not overwritten
        # 600/300 -> 1.5; 100k/100k -> 3.0; mean 2.25
        assert scores["time_efficiency"] == 2.25
        assert recorded[0].time_efficiency_score == 2.25

    def test_backfill_fills_only_empty_cells(self):
        import pandas as pd

        from desmet.harness.metrics import backfill_outcome_rubric

        execs = pd.DataFrame([
            {"execution_id": "a", "story_id": "US-001", "wall_clock_seconds": 300.0,
             "tokens_input": 90_000, "tokens_output": 10_000,
             "rubric_pipeline_completeness": None, "rubric_time_efficiency": None},
            {"execution_id": "b", "story_id": "US-001", "wall_clock_seconds": 900.0,
             "tokens_input": 1, "tokens_output": 1,
             "rubric_pipeline_completeness": 1.0, "rubric_time_efficiency": None},
            {"execution_id": "c", "story_id": "US-001", "wall_clock_seconds": 61.0,
             "tokens_input": 0, "tokens_output": 0,
             "rubric_pipeline_completeness": None, "rubric_time_efficiency": None},
        ])
        stages = pd.DataFrame(
            [{"execution_id": "a", "stage_name": s, "success": True}
             for s in ("requirements", "codegen", "testing", "deploy")]
            + [{"execution_id": "b", "stage_name": "requirements", "success": True}]
        )
        writes = {}

        class Store:
            def get_executions(self, run_id):
                return execs

            def get_stage_executions(self, run_id):
                return stages

            def update_scores(self, eid, cols):
                writes[eid] = cols

        n = backfill_outcome_rubric(Store(), "r", {"US-001": 300.0})
        assert n == 3
        assert writes["a"] == {"rubric_pipeline_completeness": 3.0, "rubric_time_efficiency": 3.0}
        # b: the evaluator's pipeline score stays; only time is filled
        # (900/300 -> 0.0, 2/100k -> 3.0, mean 1.5)
        assert writes["b"] == {"rubric_time_efficiency": 1.5}
        # c: a setup failure with no stage rows -> pipeline 0, no time score
        assert writes["c"] == {"rubric_pipeline_completeness": 0.0}
        with pytest.raises(KeyError):
            backfill_outcome_rubric(Store(), "r", {})
