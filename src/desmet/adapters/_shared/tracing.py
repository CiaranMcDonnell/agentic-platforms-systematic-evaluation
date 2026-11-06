"""Shared trace lifecycle management and result construction for adapters.

Every platform adapter needs the same boilerplate to:
  1. Start / finish an ``AgentTrace``
  2. Record messages, tool calls, and token usage
  3. Build a ``StageResult`` subclass from a completed trace

This module provides small, composable helpers that all adapters can
reuse instead of duplicating the logic.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from desmet.harness.results import StageResult
from desmet.harness.trace import AgentMessage, AgentTrace, ToolCall

# Tool names that mutate workspace state. Used by ``build_stage_result``
# to decide whether a stage did real agent work when an orchestration
# error was recorded — read-only calls (``read_file``, ``list_directory``,
# ``check_completion``) are not sufficient evidence of progress because
# the validator may pass purely on baseline-workspace files.
_PRODUCTIVE_TOOLS = frozenset({"write_file", "execute_shell", "deploy_remote"})

# Stages whose whole purpose is to change the workspace or a remote
# target. For these, "success" with no evidence of progress is treated
# as a false positive even when no error was recorded. ``requirements``
# is excluded because some platforms answer it purely in-message.
_MUTATING_STAGES = frozenset({"codegen", "testing", "deploy"})


# ── Trace lifecycle ─────────────────────────────────────────────────────


def start_trace() -> AgentTrace:
    """Create a new ``AgentTrace`` with *start_time* set to now (UTC)."""
    return AgentTrace(start_time=datetime.now(timezone.utc))


def finish_trace(
    trace: AgentTrace,
    final_state: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    """Finalize a trace.

    * Sets *end_time* to now (UTC) **only if** it has not been set yet
      (idempotent).
    * Overwrites *final_state* if a non-``None`` value is provided.
    * Appends *error* to ``trace.errors`` when given.
    """
    if trace.end_time is None:
        trace.end_time = datetime.now(timezone.utc)
    if final_state is not None:
        trace.final_state = final_state
    if error is not None:
        trace.errors.append(error)


# ── Recording helpers ───────────────────────────────────────────────────


def record_message(
    trace: AgentTrace,
    role: str,
    content: str,
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append an ``AgentMessage`` to *trace.messages*."""
    trace.messages.append(
        AgentMessage(
            role=role,
            content=content,
            timestamp=datetime.now(timezone.utc),
            metadata=metadata or {},
        )
    )


def record_usage(
    trace: AgentTrace,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    *,
    model: str | None = None,
) -> None:
    """Accumulate token usage and cost into the trace.

    When *cost_usd* is 0 and tokens are present, falls back to
    :func:`desmet.cost_calculator.estimate_cost` using live OpenRouter
    pricing data.  Pass *model* to enable the fallback.
    """
    trace.total_tokens_input += input_tokens
    trace.total_tokens_output += output_tokens
    if input_tokens or output_tokens:
        # One model response = one LLM call: the shared unit for the
        # per-stage budget (see budget.py).
        trace.metadata["llm_calls"] = trace.metadata.get("llm_calls", 0) + 1
    if cost_usd > 0:
        trace.total_cost_usd += cost_usd
    elif model and (input_tokens or output_tokens):
        from desmet.cost_calculator import estimate_cost

        cost = estimate_cost(model, input_tokens, output_tokens)
        if cost <= 0:
            # Pricing fetch failed or the model id did not resolve: this
            # call's cost is unknown, not free. Flag it so a $0 total is
            # never read as a real figure.
            trace.metadata["cost_unknown"] = True
        trace.total_cost_usd += cost


def record_tool_call(
    trace: AgentTrace,
    name: str,
    args: dict,
    result: Any,
    *,
    duration_ms: float = 0.0,
    success: bool = True,
) -> None:
    """Append a ``ToolCall`` to *trace.tool_calls*."""
    trace.tool_calls.append(
        ToolCall(
            tool_name=name,
            arguments=args,
            result=result,
            timestamp=datetime.now(timezone.utc),
            duration_ms=duration_ms,
            success=success,
        )
    )


def record_node_event(
    trace: AgentTrace,
    node: str,
    **data: Any,
) -> None:
    """Record a named graph-node event on the trace.

    Useful for capturing per-node state changes (e.g. validator retries,
    planner decisions) when streaming with ``stream_mode="updates"``.
    Each event is stored as a dict with at least a ``"node"`` key.
    """
    trace.node_events.append({"node": node, **data})


def record_llm_duration(trace: AgentTrace, duration_ms: float) -> None:
    """Accumulate LLM API call wall-clock time (ms) into the trace."""
    trace.total_llm_duration_ms += duration_ms


# ── Formatting / normalisation helpers ─────────────────────────────────


def format_tool_detail(name: str, raw_args: Any) -> str:
    """Format a tool call into a compact human-readable string.

    Handles both dict and JSON-string *raw_args*.  Returns ``name`` alone
    when the tool is not recognised or when *raw_args* cannot be parsed.
    """
    import json as _json

    args: dict[str, Any] = {}
    if isinstance(raw_args, dict):
        args = raw_args
    elif isinstance(raw_args, str):
        try:
            parsed = _json.loads(raw_args)
            if isinstance(parsed, dict):
                args = parsed
        except (ValueError, TypeError):
            pass

    if name in ("read_file", "write_file") and "path" in args:
        return f"{name} \u2192 {args['path']}"
    if name == "execute_shell" and "command" in args:
        cmd = args["command"]
        truncated = cmd[:60] + "\u2026" if len(cmd) > 60 else cmd
        return f"{name} \u2192 {truncated}"
    if name == "search_code" and "pattern" in args:
        return f"{name} \u2192 /{args['pattern']}/"
    if name == "list_directory":
        return f"{name} \u2192 {args.get('path', '.')}"
    if name == "deploy_remote" and "action" in args:
        return f"{name} \u2192 {args['action']}"
    return name


def normalize_usage(raw: Any) -> tuple[int, int]:
    """Extract ``(input_tokens, output_tokens)`` from varied usage formats.

    Supports dicts, attribute-based objects, and ``None``.  Key priority:
    ``prompt_tokens`` > ``input_tokens`` > ``input_token_count`` (and the
    corresponding output variants).
    """
    if raw is None:
        return (0, 0)

    if isinstance(raw, dict):
        inp = next(
            (
                raw[k]
                for k in (
                    "prompt_tokens",
                    "input_tokens",
                    "input_token_count",
                    "prompt_token_count",
                )
                if raw.get(k) is not None
            ),
            0,
        )
        out = next(
            (
                raw[k]
                for k in (
                    "completion_tokens",
                    "output_tokens",
                    "output_token_count",
                    "candidates_token_count",
                )
                if raw.get(k) is not None
            ),
            0,
        )
        return (int(inp), int(out))

    # Attribute-based object
    inp = next(
        (
            getattr(raw, k)
            for k in ("prompt_tokens", "input_tokens", "input_token_count", "prompt_token_count")
            if getattr(raw, k, None)
        ),
        0,
    )
    out = next(
        (
            getattr(raw, k)
            for k in (
                "completion_tokens",
                "output_tokens",
                "output_token_count",
                "candidates_token_count",
            )
            if getattr(raw, k, None)
        ),
        0,
    )
    return (int(inp), int(out))


# ── Automated framework metrics ───────────────────────────────────────

_DUPLICATE_CHECK_TOOLS = frozenset({"read_file", "list_directory", "search_code"})


def compute_framework_metrics(
    trace: AgentTrace,
    max_iterations: int,
) -> dict[str, float | None]:
    """Compute automated framework metrics from a completed stage trace.

    All metrics measure framework orchestration quality, not LLM output.
    Returns a dict of metric_name -> value (or None when unavailable).
    """
    import json as _json

    total_tokens = trace.total_tokens_input + trace.total_tokens_output
    tool_calls = trace.tool_calls

    # Tokens per stage
    tokens_per_stage = float(total_tokens)

    # Usage known only as an aggregate (budget.mark_usage_fallback): the
    # call count, and so the iteration ratio, are unknown.
    calls_unknown = bool(trace.metadata.get("usage_fallback"))

    # Iteration ratio
    iteration_ratio: float | None = (
        trace.total_iterations / max_iterations if max_iterations > 0 else 0.0
    )
    if calls_unknown:
        iteration_ratio = None

    # First-action latency
    first_action_latency_ms: float | None = None
    if tool_calls and trace.start_time is not None:
        first_tc = min(tool_calls, key=lambda tc: tc.timestamp)
        delta = (first_tc.timestamp - trace.start_time).total_seconds()
        first_action_latency_ms = max(0.0, delta * 1000.0)

    # Redundant tool call rate
    checkable = [tc for tc in tool_calls if tc.tool_name in _DUPLICATE_CHECK_TOOLS]
    if checkable:
        seen: set[str] = set()
        duplicates = 0
        for tc in checkable:
            key = tc.tool_name + "|" + _json.dumps(tc.arguments, sort_keys=True)
            if key in seen:
                duplicates += 1
            else:
                seen.add(key)
        redundant_tool_call_rate = duplicates / len(checkable)
    else:
        redundant_tool_call_rate = 0.0

    # Tool failure rate
    if tool_calls:
        failed = sum(1 for tc in tool_calls if not tc.success)
        tool_failure_rate = failed / len(tool_calls)
    else:
        tool_failure_rate = 0.0

    # Framework overhead
    if trace.total_llm_duration_ms > 0:
        wall_ms = trace.duration_seconds * 1000.0
        framework_overhead_ms: float | None = max(0.0, wall_ms - trace.total_llm_duration_ms)
    else:
        framework_overhead_ms = None

    metrics: dict[str, float | None] = {
        "tokens_per_stage": tokens_per_stage,
        "iteration_ratio": round(iteration_ratio, 4) if iteration_ratio is not None else None,
        "first_action_latency_ms": (
            round(first_action_latency_ms, 1) if first_action_latency_ms is not None else None
        ),
        "redundant_tool_call_rate": round(redundant_tool_call_rate, 4),
        "tool_failure_rate": round(tool_failure_rate, 4),
        "framework_overhead_ms": (
            round(framework_overhead_ms, 1) if framework_overhead_ms is not None else None
        ),
        # Per-stage LLM-call budget (budget.py): calls used, and 1.0 when
        # the stage stopped because the budget ran out.
        "llm_calls": None if calls_unknown else float(trace.metadata.get("llm_calls", 0)),
        "budget_exhausted": 1.0 if trace.metadata.get("budget_exhausted") else 0.0,
    }
    if calls_unknown:
        metrics["usage_fallback"] = 1.0
    if trace.metadata.get("cost_unknown"):
        metrics["cost_unknown"] = 1.0
    # LLM calls abandoned at the total-time deadline (deadline.py); reset
    # at each stage start.  Always written, so 0 is told apart from data
    # recorded before the deadline existed (key absent).
    from desmet.adapters._shared.deadline import deadline_hits

    metrics["llm_deadline_hits"] = float(deadline_hits())
    return metrics


# ── Result construction ─────────────────────────────────────────────────


def build_stage_result(
    result_cls: type[StageResult],
    platform_id: str,
    stage_name: str,
    trace: AgentTrace,
    success: bool,
    iterations: int,
    error_message: str | None = None,
    workspace_changed: bool | None = None,
    **extra_fields: Any,
) -> StageResult:
    """Construct a ``StageResult`` subclass from trace data.

    Derives timing, token counts, and tool-call count directly from the
    trace so that callers never need to compute them manually.

    If *trace.end_time* has not been set, ``finish_trace()`` is called
    automatically so that ``wall_clock_seconds`` is meaningful.

    ``completed`` defaults to *success* but can be overridden via
    *extra_fields*.
    """
    # Auto-finish the trace if the caller forgot.
    if trace.end_time is None:
        finish_trace(trace)

    completed = extra_fields.pop("completed", success)

    # Propagate swallowed errors from the trace when the caller didn't
    # pass one explicitly.  ADK (and any adapter that catches its own
    # pipeline exceptions) appends to ``trace.errors``; without this
    # fallback those failures never reach ``StageResult.error_message``
    # and look like silent success-with-no-tools in the results JSON.
    if error_message is None and trace.errors:
        error_message = trace.errors[0]

    # Guard against orchestration-failure false positives.  A stage that
    # raised mid-run AND made no *productive* tool call has done no real
    # agent work; any "success" from the validator is purely satisfied
    # by baseline-workspace files produced in earlier stages or shipped
    # with the baseline workspace itself (e.g. ``tests/test_health.py``).
    #
    # Originally keyed on ``not trace.tool_calls`` (zero tools) after the
    # MAF/Bedrock incident, but that missed the ADK testing failure mode
    # where a JSON-parse crash in the pipeline aborted after a single
    # ``read_file`` call — the read passes the empty-list check but the
    # stage produced no test artifacts. Demote instead when no tool call
    # in this stage *mutated* workspace state.
    #
    # For mutating stages the guard also fires without an error: a
    # codegen/testing/deploy stage that neither called a productive tool
    # nor changed the workspace has done nothing, whatever the validator
    # says. ``workspace_changed`` (from a before/after snapshot) covers
    # platforms whose tool-call reporting is lossy; when the caller
    # doesn't supply it we only trust the error-gated rule.
    made_progress = bool(workspace_changed) or any(
        tc.tool_name in _PRODUCTIVE_TOOLS for tc in trace.tool_calls
    )
    no_op_mutating_stage = stage_name in _MUTATING_STAGES and workspace_changed is not None
    if success and not made_progress and (trace.errors or no_op_mutating_stage):
        success = False
        completed = False
        if error_message is None:
            error_message = (
                f"No productive tool call or workspace change in {stage_name} stage"
            )

    return result_cls(
        platform_id=platform_id,
        stage_name=stage_name,
        success=success,
        completed=completed,
        error_message=error_message,
        trace=trace,
        wall_clock_seconds=trace.duration_seconds,
        iterations=iterations,
        tool_calls_count=len(trace.tool_calls),
        tokens_input=trace.total_tokens_input,
        tokens_output=trace.total_tokens_output,
        cost_usd=trace.total_cost_usd,
        start_time=trace.start_time,
        end_time=trace.end_time,
        **extra_fields,
    )
