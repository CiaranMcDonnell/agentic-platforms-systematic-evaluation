"""Automated rubric scoring from trace-derived signals.

DESMET uses 0-3 rubric scores per dimension, aggregated to a 1-5 Likert
at the platform level.  Five rubric dimensions are reducible to recorded
signals.  From the trace:

* ``tool_integration``  — framework's tool-dispatch reliability.
* ``error_recovery``    — framework recovers from tool failures.
* ``trace_quality``     — trace carries enough signal to analyse.

From the execution's outcome (``outcome_rubric_scores``):

* ``pipeline_completeness`` — share of the expected stages that passed.
  The harness runs every stage unattended, so none is bridged by hand.
* ``time_efficiency``   — wall-clock time and tokens against the
  scenario's budgets.

``autonomy`` stays with the human evaluator in the web UI: no adapter
logs interventions, and judging whether one was substantive needs the
trace.  An auto-derived score never overwrites one the evaluator set.

All scoring functions are pure and side-effect free.
"""

from __future__ import annotations

from typing import Any

from desmet.harness.trace import AgentTrace


def score_tool_integration(framework_metrics: dict[str, Any]) -> float:
    """Score tool-dispatch quality on a 0-3 scale.

    Formula: ``3 * (0.7 * (1 - tool_failure_rate) + 0.3 * (1 - redundant_tool_call_rate))``.

    Weighting rationale: tool failure is a stronger negative signal than
    redundancy (a failed call is broken dispatch; a redundant call is
    wasted dispatch).  Missing metrics are treated as 0 (no evidence of
    problems) so that platforms with no tool calls at all don't get
    penalised — they just score the default 3.0.
    """
    failure = float(framework_metrics.get("tool_failure_rate") or 0.0)
    redundant = float(framework_metrics.get("redundant_tool_call_rate") or 0.0)
    health = 0.7 * (1.0 - failure) + 0.3 * (1.0 - redundant)
    return round(max(0.0, min(3.0, 3.0 * health)), 2)


def score_error_recovery(
    success: bool,
    framework_metrics: dict[str, Any],
) -> float:
    """Score error recovery on a 0-3 scale.

    * Stage failed: 0.0 (the framework did not recover).
    * Stage succeeded with no tool failures: 2.0 (nothing to recover
      from; credit withheld because recovery capability was not
      exercised — we cannot rate what we did not observe).
    * Stage succeeded with non-zero tool failures: 3.0 (framework
      recovered from observable failures).

    The 2.0 value is the per-dimension "conservative default" used
    throughout this module: it withholds the top-band score (2/3 of
    3.0) when the scoring signal is absent, rather than awarding 0
    (which would penalise platforms that happen to succeed cleanly) or
    3 (which would conflate "no errors observed" with "recovered well
    from errors").  Platforms wanting full credit on this dimension
    must demonstrate recovery from real failures.
    """
    if not success:
        return 0.0
    failure = float(framework_metrics.get("tool_failure_rate") or 0.0)
    return 2.0 if failure == 0.0 else 3.0


def score_trace_quality(
    trace: AgentTrace,
    framework_metrics: dict[str, Any],
) -> float:
    """Score trace completeness on a 0-3 scale.

    Three binary signals, each worth 1.0:

    1. first-action latency is populated.
    2. framework-overhead is populated.
    3. every recorded tool call has a duration.

    An empty tool-call list satisfies signal 3 — the signal measures
    whether the tracing layer records durations for the calls it
    captures, not whether calls were captured at all.  Pathological
    "no tool calls made" runs are caught by other dimensions
    (pipeline_completeness, tool_integration via the iteration ratio),
    so double-penalising them here would skew the trace-quality
    dimension away from its intended meaning.
    """
    signals = 0
    if framework_metrics.get("first_action_latency_ms") is not None:
        signals += 1
    if framework_metrics.get("framework_overhead_ms") is not None:
        signals += 1
    if not trace.tool_calls or all(tc.duration_ms is not None for tc in trace.tool_calls):
        signals += 1
    return round((signals / 3.0) * 3.0, 2)


# Dimensions only the evaluator can score; an execution counts as scored
# once all of these are set (the rest are filled automatically).
MANUAL_DIMENSIONS = ("autonomy",)

# Per-scenario token budget; the same value the Efficiency score uses
# (metrics.EvaluationMetrics.calculate_dimension_scores).
TOKEN_BUDGET = 100_000


def score_pipeline_completeness(stages_passed: int, stages_expected: int) -> float | None:
    """Share of the expected stages that passed, on a 0-3 scale.

    ``None`` when no stages were expected (nothing to score).
    """
    if stages_expected <= 0:
        return None
    share = max(0, min(stages_passed, stages_expected)) / stages_expected
    return round(3.0 * share, 2)


def _budget_component(ratio: float) -> float:
    """0-3 for consumption/budget: 3 at or under budget, 0 at 3x budget.

    The Efficiency score's component ``max(1, 5 - 2(r - 1))`` (1-5),
    rescaled linearly to 0-3, so the rubric and the Likert agree.
    """
    return max(0.0, min(3.0, 3.0 - 1.5 * (ratio - 1.0)))


def score_time_efficiency(
    wall_clock_seconds: float | None,
    tokens_total: int | None,
    time_budget_seconds: float,
    token_budget: int = TOKEN_BUDGET,
) -> float | None:
    """Wall-clock time and tokens against the scenario budgets, 0-3.

    Mean of the two budget components; a component without a measurement
    or a budget is left out, and ``None`` is returned if both are.
    """
    parts = []
    if wall_clock_seconds is not None and time_budget_seconds and time_budget_seconds > 0:
        parts.append(_budget_component(wall_clock_seconds / time_budget_seconds))
    if tokens_total is not None and token_budget > 0:
        parts.append(_budget_component(tokens_total / token_budget))
    if not parts:
        return None
    return round(sum(parts) / len(parts), 2)


def outcome_rubric_scores(
    stage_success: dict[str, bool],
    stages_expected: int,
    wall_clock_seconds: float | None,
    tokens_total: int | None,
    time_budget_seconds: float,
) -> dict[str, float]:
    """``pipeline_completeness`` and ``time_efficiency`` for one execution.

    *stage_success* maps each stage that ran to whether it passed.  An
    execution in which no stage ran gets a pipeline score of 0 and no
    time score (its wall-clock time measures nothing).
    """
    out: dict[str, float] = {}
    pc = score_pipeline_completeness(sum(bool(v) for v in stage_success.values()), stages_expected)
    if pc is not None:
        out["pipeline_completeness"] = pc
    if stage_success:
        te = score_time_efficiency(wall_clock_seconds, tokens_total, time_budget_seconds)
        if te is not None:
            out["time_efficiency"] = te
    return out


def compute_auto_rubric_scores(
    success: bool,
    framework_metrics: dict[str, Any],
    trace: AgentTrace,
) -> dict[str, float]:
    """Return the three auto-derivable rubric scores as a dict.

    Keys match the ``StoryMetrics.*_score`` / DB ``rubric_*`` columns.
    """
    return {
        "tool_integration": score_tool_integration(framework_metrics),
        "error_recovery": score_error_recovery(success, framework_metrics),
        "trace_quality": score_trace_quality(trace, framework_metrics),
    }
