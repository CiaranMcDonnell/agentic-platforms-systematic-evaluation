"""
LangGraph Platform Adapter — three compiled subgraphs with InMemorySaver checkpointing.

Architecture:
  ParentGraph: planner → executor → reviewer → (retry | END)
  Each stage is a compiled SubGraph with private SubgraphState.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from typing_extensions import TypedDict

from desmet.adapters._shared.budget import (
    budget_exhausted,
    mark_budget_exhausted,
    remaining_llm_calls,
)
from desmet.adapters._shared.base import ToolAgentAdapter
from desmet.adapters._shared.planning import ImplementationPlan, build_executor_instructions, format_plan_text, parse_plan_text
from desmet.adapters._shared.prompts import get_stage_persona, get_sub_persona
from desmet.adapters._shared.tools import ToolFormat, split_tools
from desmet.adapters._shared.observation import ObservationCollector
from desmet.adapters._shared.retry import ProgressReporter, RetryPolicy
from desmet.adapters._shared.tracing import record_node_event
from desmet.adapters.registry import load_platform_info
from desmet.harness.context import StageContext
from desmet.harness.models import PlatformInfo
from desmet.llm_config import Provider
from desmet.llm_config import get_config as get_llm_config
from desmet.observability import get_langchain_callback


_log = logging.getLogger(__name__)


# ── State schemas ──────────────────────────────────────────────────────────


class ParentState(TypedDict):
    """Shared state threaded through the parent graph."""

    prompt: str
    system_msg: str | None
    plan: str
    plan_obj: ImplementationPlan | None
    stage: str
    workspace: str
    retry_count: int
    validator_passed: bool
    last_validator_feedback: str
    iterations: int


class SubgraphState(TypedDict):
    """Private per-subgraph state with message accumulation."""

    messages: Annotated[list[BaseMessage], add_messages]


# ── Plan parser ────────────────────────────────────────────────────────────


def parse_plan(plan_text: str) -> list[dict]:
    """Split a numbered or dashed plan into step dicts.

    Each step is ``{"text": str, "parallel": bool}``.
    Delegates to shared ``parse_plan_text`` for the actual parsing.
    """
    if not plan_text or not plan_text.strip():
        return []
    plan, flags = parse_plan_text(plan_text, include_parallel=True)
    return [{"text": s, "parallel": p} for s, p in zip(plan.steps, flags)]


async def _aiter_with_heartbeat(
    stream: AsyncIterator[Any],
    label: str,
    progress: ProgressReporter | None,
    interval: float = 5.0,
) -> AsyncIterator[Any]:
    """Yield from *stream*, emitting a wall-clock heartbeat between chunks.

    LangGraph's ``astream(stream_mode="updates")`` only yields when a
    node finishes executing.  When a single LLM call inside an executor
    node takes 60+ seconds (Gemini rate-limit retry, large context, slow
    model), no chunk is produced and the UI looks frozen.  This wrapper
    races each chunk against an ``asyncio.sleep(interval)`` and emits
    ``progress.waiting(label, elapsed)`` whenever the sleep wins,
    *without* cancelling the underlying stream task.
    """
    aiter = stream.__aiter__()
    while True:
        next_task = asyncio.ensure_future(aiter.__anext__())
        chunk_t0 = time.monotonic()
        while not next_task.done():
            done, _ = await asyncio.wait({next_task}, timeout=interval)
            if next_task in done:
                break
            if progress is not None:
                elapsed = max(1, int(time.monotonic() - chunk_t0))
                progress.waiting(label, elapsed)
        try:
            chunk = next_task.result()
        except StopAsyncIteration:
            return
        yield chunk


# ── Adapter ────────────────────────────────────────────────────────────────


class LangGraphAdapter(ToolAgentAdapter):
    """LangGraph adapter using three compiled subgraphs with InMemorySaver checkpointing."""

    TOOL_FORMAT = ToolFormat.LANGCHAIN

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._llm = None
        self._model_name: str | None = None
        self._last_langsmith_run_id: str | None = None

    def _get_model_name(self) -> str | None:
        return self._model_name

    @property
    def platform_info(self) -> PlatformInfo:
        info = load_platform_info("langgraph")
        info.version = self._get_version()
        return info

    def _get_version(self) -> str:
        try:
            import langgraph

            return getattr(langgraph, "__version__", "unknown")
        except ImportError:
            return "not installed"

    async def initialize(self) -> None:
        try:
            cfg = get_llm_config(model=self.config.get("model"))
            self._llm = self._create_chat_model(cfg)
            self._model_name = cfg.model
            self._initialized = True
        except ImportError as e:
            raise RuntimeError(f"Failed to import LangGraph: {e}")
        except Exception as e:
            raise RuntimeError(f"Failed to initialize LangGraph: {e}")

    @staticmethod
    def _create_chat_model(cfg):
        if cfg.provider == Provider.ANTHROPIC:
            from langchain_anthropic import ChatAnthropic

            return ChatAnthropic(
                model=cfg.model,
                temperature=cfg.temperature,
                api_key=cfg.api_key,
                timeout=cfg.timeout_seconds,
                max_retries=cfg.max_retries,
            )
        from langchain_openai import ChatOpenAI

        from desmet.adapters._shared.deadline import (
            deadline_async_http_client,
            deadline_http_client,
        )

        kwargs: dict = dict(
            model=cfg.model,
            temperature=cfg.temperature,
            api_key=cfg.api_key,
            timeout=cfg.timeout_seconds,
            max_retries=cfg.max_retries,
            # Total-time cap per call (deadline.py), same on every platform.
            http_client=deadline_http_client(cfg),
            http_async_client=deadline_async_http_client(cfg),
        )
        if cfg.base_url:
            kwargs["base_url"] = cfg.base_url
        return ChatOpenAI(**kwargs)

    async def shutdown(self) -> None:
        self._llm = None
        self._initialized = False

    async def health_check(self) -> bool:
        if not self._initialized or self._llm is None:
            return False
        try:
            response = await self._llm.ainvoke("Say 'ok'")
            return len(response.content) > 0
        except Exception:
            return False

    # ── Subgraph builders ──────────────────────────────────────────────────

    def _build_planner_subgraph(self, llm, collector: ObservationCollector | None = None) -> Any:
        """Single 'plan' node: Technical Lead persona produces a numbered plan.

        Tries LangChain structured output first (``with_structured_output``),
        falls back to free-text parsing when the provider does not support it.
        The structured ``ImplementationPlan`` (if obtained) is stashed in the
        response metadata so the parent wrapper can extract it.

        ``collector`` is optional; when provided, the planner records
        ``plan_source`` in ``trace.metadata`` and appends to ``trace.errors``
        on unexpected structured-output failures so runs are auditable.
        """
        planner_persona = get_sub_persona("planner")

        async def plan_node(state: SubgraphState) -> dict:
            from langchain_core.messages import AIMessage

            sys = SystemMessage(
                content=(
                    f"You are a {planner_persona.role}. {planner_persona.backstory}\n\n"
                    "Produce a concise numbered implementation plan. "
                    "List steps, files to create, and files to modify. "
                    "Mark independent steps that can run concurrently with [PARALLEL]."
                )
            )
            messages = [sys] + state["messages"]

            # Try structured output first. Use include_raw=True so usage_metadata
            # from the underlying LLM call is preserved — otherwise the structured
            # path silently discards planner tokens while the free-text fallback
            # records them, biasing cost metrics depending on which path ran.
            plan: ImplementationPlan | None = None
            raw_msg = None
            plan_source = "structured"
            try:
                structured_llm = llm.with_structured_output(
                    ImplementationPlan, include_raw=True
                )
                result = await structured_llm.ainvoke(messages)
                if isinstance(result, dict):
                    raw_msg = result.get("raw")
                    parsed = result.get("parsed")
                    if isinstance(parsed, ImplementationPlan):
                        plan = parsed
                elif isinstance(result, ImplementationPlan):
                    # Defensive: some LangChain versions may still return the
                    # parsed model directly despite include_raw=True.
                    plan = result
            except (NotImplementedError, TypeError, ValueError) as exc:
                # Known provider/model incompatibilities with structured output.
                _log.warning("Structured planner unavailable; falling back to free-text: %s", exc)
                plan_source = "freetext"
            except Exception as exc:  # noqa: BLE001 — we want to record, not suppress
                # Unexpected failure — record to trace.errors so the run is auditable.
                _log.warning("Structured planner failed unexpectedly: %s", exc)
                if collector is not None:
                    collector.trace.errors.append(
                        f"planner_structured_failed: {type(exc).__name__}: {exc}"
                    )
                plan_source = "fallback_error"

            if plan is not None:
                plan_text_str, _ = format_plan_text(plan)
                all_files = plan.files_to_create + plan.files_to_modify
                if all_files:
                    plan_text_str += "\n\nFiles: " + ", ".join(all_files)
                plan_text = plan_text_str
                # Synthesize an AIMessage carrying the text + plan object.
                # Copy usage_metadata and response_metadata from the raw LLM
                # response so _extract_and_record_usage sees planner tokens.
                raw_resp_meta = getattr(raw_msg, "response_metadata", None) or {}
                response = AIMessage(
                    content=plan_text,
                    response_metadata={**raw_resp_meta, "_plan_obj": plan},
                    usage_metadata=getattr(raw_msg, "usage_metadata", None),
                )
                if collector is not None:
                    collector.trace.metadata["plan_source"] = plan_source
                return {"messages": [response]}

            # Fallback: free-text plan.  A structured attempt that returned
            # a response but no parsed plan was still a paid LLM call (the
            # wrapper only sees the message returned below): record it.
            if raw_msg is not None and collector is not None:
                raw_meta = getattr(raw_msg, "response_metadata", None) or {}
                collector.record_llm_response(
                    raw_usage=raw_meta.get("token_usage") or raw_meta.get("usage")
                )
            if plan_source == "structured":
                plan_source = "freetext"
            response = await llm.ainvoke(messages)
            if collector is not None:
                collector.trace.metadata["plan_source"] = plan_source
            return {"messages": [response]}

        builder = StateGraph(SubgraphState)
        builder.add_node("plan", plan_node)
        builder.add_edge(START, "plan")
        builder.add_edge("plan", END)
        return builder.compile()

    def _build_executor_subgraph(self, llm, tools: list) -> Any:
        """executor_node ⇄ tool_node loop: executes the plan using tools."""
        llm_with_tools = llm.bind_tools(tools) if tools else llm

        async def executor_node(state: SubgraphState) -> dict:
            response = await llm_with_tools.ainvoke(state["messages"])
            return {"messages": [response]}

        def route_executor(state: SubgraphState) -> str:
            last = state["messages"][-1] if state["messages"] else None
            if last and getattr(last, "tool_calls", None):
                return "tool_node"
            return END

        builder = StateGraph(SubgraphState)
        builder.add_node("executor_node", executor_node)
        builder.add_node("tool_node", ToolNode(tools, handle_tool_errors=True))
        builder.add_edge(START, "executor_node")
        builder.add_conditional_edges("executor_node", route_executor)
        builder.add_edge("tool_node", "executor_node")
        return builder.compile()

    def _build_reviewer_subgraph(self, llm, tools: list) -> Any:
        """review ⇄ tool_node loop: Code Reviewer inspects the workspace.

        Previously a single node with tools bound but no ToolNode, so its
        tool calls were never executed — unlike the reviewers in the other
        adapters, which really inspect the workspace.
        """
        reviewer_persona = get_sub_persona("reviewer")
        llm_with_tools = llm.bind_tools(tools) if tools else llm
        sys = SystemMessage(
            content=f"You are a {reviewer_persona.role}. {reviewer_persona.backstory}"
        )

        async def review_node(state: SubgraphState) -> dict:
            response = await llm_with_tools.ainvoke([sys] + state["messages"])
            return {"messages": [response]}

        def route_review(state: SubgraphState) -> str:
            last = state["messages"][-1] if state["messages"] else None
            if tools and last and getattr(last, "tool_calls", None):
                return "tool_node"
            return END

        builder = StateGraph(SubgraphState)
        builder.add_node("review", review_node)
        builder.add_edge(START, "review")
        builder.add_conditional_edges("review", route_review)
        if tools:
            builder.add_node("tool_node", ToolNode(tools, handle_tool_errors=True))
            builder.add_edge("tool_node", "review")
        return builder.compile()

    # ── Parent graph builder ───────────────────────────────────────────────

    def _build_graph(
        self, llm, tools: list, collector=None, policy=None, progress=None, budget: int | None = None
    ) -> Any:
        """Build and compile the parent StateGraph with three subgraph nodes.

        Returns a compiled StateGraph (not a tuple).
        ``collector`` is optional; if provided, token usage is recorded during streaming.
        ``progress`` is a :class:`ProgressReporter`; if provided, subgraph wrappers emit
        per-tool-call progress during execution.
        ``policy`` is a :class:`RetryPolicy`; if provided, workspace validation uses it.
        """

        executor_tools, reviewer_tools = split_tools(tools, self.TOOL_FORMAT)

        planner_sg = self._build_planner_subgraph(llm, collector=collector)
        executor_sg = self._build_executor_subgraph(llm, executor_tools)
        reviewer_sg = self._build_reviewer_subgraph(llm, reviewer_tools)

        # ── Helper: extract token usage from a message ──────────────────
        def _extract_and_record_usage(msg: BaseMessage, duration_ms: float = 0.0) -> None:
            if collector is None:
                return
            resp_meta = getattr(msg, "response_metadata", {})
            raw_usage = resp_meta.get("token_usage") or resp_meta.get("usage")
            collector.record_llm_response(raw_usage=raw_usage, duration_ms=duration_ms)

        # ── Wrapper: planner ────────────────────────────────────────────
        async def planner_wrapper(state: ParentState, config: RunnableConfig) -> dict:
            messages: list[BaseMessage] = []
            if state.get("system_msg"):
                messages.append(SystemMessage(content=state["system_msg"]))
            messages.append(HumanMessage(content=state["prompt"]))

            if progress is not None:
                progress.agent_status("planner", "generating plan...")

            result = await planner_sg.ainvoke({"messages": messages}, config=config)
            last_msg = result["messages"][-1] if result["messages"] else None
            plan_text = getattr(last_msg, "content", "") if last_msg else ""

            # Extract structured plan from response metadata (if available)
            resp_meta = getattr(last_msg, "response_metadata", {}) or {}
            plan_obj: ImplementationPlan | None = resp_meta.get("_plan_obj")

            if plan_obj is None:
                # Build a fallback ImplementationPlan from text parsing
                parsed = parse_plan(plan_text)
                plan_obj = ImplementationPlan(
                    steps=[s["text"] for s in parsed] if parsed else [plan_text],
                    files_to_create=[],
                    files_to_modify=[],
                )

            if last_msg:
                _extract_and_record_usage(last_msg)
                if collector is not None:
                    collector.record_message("assistant", plan_text, metadata={"node": "planner"})

            if progress is not None:
                step_count = len(plan_obj.steps)
                progress.agent_status("planner", f"done — {step_count} steps planned")

            return {
                "plan": plan_text,
                "plan_obj": plan_obj,
                "iterations": state.get("iterations", 0) + 1,
            }

        def _remaining(budget: int | None) -> int | None:
            """LLM calls left in the stage budget; None when not enforced."""
            if budget is None or collector is None:
                return None
            return remaining_llm_calls(collector.trace, budget)

        # ── Wrapper: executor ───────────────────────────────────────────
        async def executor_wrapper(state: ParentState, config: RunnableConfig) -> dict:
            stage = state["stage"]
            plan = state.get("plan", "")
            plan_obj: ImplementationPlan | None = state.get("plan_obj")
            workspace = state.get("workspace", "")
            system_msg = state.get("system_msg")
            retry_count = state.get("retry_count", 0)
            last_feedback = state.get("last_validator_feedback", "")

            executor_persona = get_stage_persona(stage)

            # Build enriched executor instructions matching OpenAI/AF adapters
            if plan_obj is not None:
                sys_content = build_executor_instructions(
                    executor_persona, plan_obj, system_msg,
                    stage=stage, workspace=workspace,
                )
            else:
                sys_content = (
                    f"{executor_persona.backstory}\n\n{plan}\n"
                    f"\nStage: {stage}\nWorking directory: {workspace}"
                )
            max_retries = policy.max_retries if policy else 3
            if retry_count > 0:
                sys_content += (
                    f"\n\nThis is retry attempt {retry_count}/{max_retries}. "
                    f"The previous attempt failed validation with this feedback:\n"
                    f"{last_feedback or '(no feedback available)'}\n"
                    f"Address the specific issue above before stopping."
                )

            messages: list[BaseMessage] = [
                SystemMessage(content=sys_content),
                HumanMessage(content=state["prompt"]),
            ]

            # Stream the executor subgraph so we can emit per-tool progress.
            # Wrap the stream in _aiter_with_heartbeat so a long-running
            # LLM call inside executor_node still emits "[executor]
            # waiting on LLM (Ns)..." every 5 seconds — otherwise the
            # UI looks frozen for the whole duration of the call (e.g.
            # Gemini rate-limit retries during the deploy stage).
            # Shared per-stage LLM-call budget (budget.py).  Each executor
            # LLM call plus its tool step is two graph steps, so the pass's
            # recursion_limit is twice the calls the budget has left.
            remaining = _remaining(budget)
            if remaining is not None and remaining <= 0:
                mark_budget_exhausted(collector.trace)
                return {"validator_passed": False, "retry_count": _max_attempts}
            sub_config = (
                {**config, "recursion_limit": 2 * remaining} if remaining is not None else config
            )

            llm_call_count = 0

            async def _stream_executor() -> None:
                nonlocal llm_call_count
                base_stream = executor_sg.astream(
                    {"messages": messages}, config=sub_config, stream_mode="updates",
                )
                async for chunk in _aiter_with_heartbeat(
                    base_stream, "executor", progress,
                ):
                    for node_name, node_update in chunk.items():
                        if not node_update or not isinstance(node_update, dict):
                            continue
                        for msg in node_update.get("messages", []):
                            _extract_and_record_usage(msg)

                            # Record messages in trace
                            content = getattr(msg, "content", "")
                            if content and collector is not None:
                                collector.record_message(
                                    getattr(msg, "type", "assistant"),
                                    str(content),
                                    metadata={"node": f"executor/{node_name}"},
                                )

                            # Count LLM calls
                            if hasattr(msg, "response_metadata") and msg.response_metadata:
                                llm_call_count += 1

                            # Record and report tool calls
                            for tc in getattr(msg, "tool_calls", []):
                                tc_name = tc.get("name", "unknown")
                                tc_args = tc.get("args", {})
                                if collector is not None:
                                    collector.record_tool_execution(tc_name, tc_args, "")
                                if progress is not None:
                                    progress.tool_call(tc_name, tc_args)

                        # Heartbeat for long-running executor loops
                        if progress is not None and node_name == "executor_node":
                            progress.heartbeat(llm_call_count, "executor")

            exhausted = False
            try:
                await _stream_executor()
            except GraphRecursionError:
                # recursion_limit is the remaining budget: it is spent.
                exhausted = True
                if collector is not None:
                    mark_budget_exhausted(collector.trace)

            passed, feedback = policy.validate() if policy else (False, "")
            new_retry = retry_count + 1

            if collector is not None:
                record_node_event(
                    collector.trace,
                    "executor_node",
                    validator_passed=passed,
                    retry_count=new_retry,
                )

            return {
                "validator_passed": passed,
                "last_validator_feedback": feedback,
                # A spent budget ends the stage: no further attempts.
                "retry_count": _max_attempts if exhausted else new_retry,
                "iterations": state.get("iterations", 0) + max(llm_call_count, 1),
            }

        # ── Wrapper: reviewer ───────────────────────────────────────────
        async def reviewer_wrapper(state: ParentState, config: RunnableConfig) -> dict:
            stage = state["stage"]
            plan = state.get("plan", "")
            workspace = state.get("workspace", "")

            if progress is not None:
                progress.agent_status("reviewer", "reviewing workspace...")

            messages: list[BaseMessage] = [
                HumanMessage(
                    content=(
                        f"Review the workspace for stage '{stage}'.\n"
                        f"Plan:\n{plan}\n"
                        f"Workspace: {workspace}\n"
                        "Verify all required artefacts are present and correct."
                    )
                )
            ]

            remaining = _remaining(budget)
            if remaining is not None and remaining <= 0:
                mark_budget_exhausted(collector.trace)
                return {}
            sub_config = (
                {**config, "recursion_limit": 2 * remaining} if remaining is not None else config
            )
            # Stream updates (as the executor does) rather than ainvoke, so
            # the messages produced before a GraphRecursionError survive it
            # and their tokens / LLM calls are recorded below.
            reviewer_msgs: list[BaseMessage] = []
            reviewer_t0 = time.monotonic()
            try:
                async for chunk in reviewer_sg.astream(
                    {"messages": messages}, config=sub_config, stream_mode="updates",
                ):
                    for node_update in chunk.values():
                        if isinstance(node_update, dict):
                            reviewer_msgs.extend(node_update.get("messages", []))
            except GraphRecursionError:
                # recursion_limit is the remaining budget: it is spent.
                if collector is not None:
                    mark_budget_exhausted(collector.trace)
            result = {"messages": reviewer_msgs}
            reviewer_duration = (time.monotonic() - reviewer_t0) * 1000

            # Fold the reviewer wall-clock duration into the FIRST per-message
            # usage record so it is recorded once (not added on top of the
            # per-message records). Subsequent messages record usage only
            # (duration_ms=0.0). This avoids double-counting duration in
            # _llm_duration_total_ms, which was biasing Efficiency metrics.
            first = True
            llm_call_count = 0
            for msg in result.get("messages", []):
                _extract_and_record_usage(
                    msg,
                    duration_ms=reviewer_duration if first else 0.0,
                )
                first = False
                if getattr(msg, "response_metadata", None):
                    llm_call_count += 1
                for tc in getattr(msg, "tool_calls", []):
                    tc_name = tc.get("name", "unknown")
                    tc_args = tc.get("args", {})
                    if collector is not None:
                        collector.record_tool_execution(tc_name, tc_args, "")
                    if progress is not None:
                        progress.tool_call(tc_name, tc_args)

            # Edge case: reviewer produced 0 messages (e.g., subgraph errored).
            # Still record the wall-clock so _llm_duration_total_ms isn't under-counted.
            if first and collector is not None:
                collector.record_llm_response(raw_usage=None, duration_ms=reviewer_duration)

            last_msg = result["messages"][-1] if result.get("messages") else None
            if last_msg and collector is not None:
                content = getattr(last_msg, "content", None)
                # Content may be empty when the LLM returns tool calls only;
                # still record the message so the reviewer appears in the graph.
                text = str(content) if content else "(reviewer tool call)"
                collector.record_message("assistant", text, metadata={"node": "reviewer"})
                record_node_event(collector.trace, "reviewer", validator_passed=state.get("validator_passed", False))

            if progress is not None:
                progress.agent_status("reviewer", "done")

            update: dict = {"iterations": state.get("iterations", 0) + max(llm_call_count, 1)}
            # Hand the reviewer's verdict to the next executor attempt, as the
            # other adapters' reviewers feed their manager/next loop.
            review_text = str(getattr(last_msg, "content", "") or "") if last_msg else ""
            if review_text and not state.get("validator_passed"):
                update["last_validator_feedback"] = (
                    f"{state.get('last_validator_feedback', '')}\n\nReviewer: {review_text}"
                ).strip()
            return update

        # ── Conditional edge after reviewer ─────────────────────────────
        # retry_count counts completed executor passes.  Allow the same
        # number of attempts as the other adapters (RetryPolicy.total_attempts,
        # i.e. 1 + max_retries); comparing against max_retries gave LangGraph
        # one attempt fewer.
        _max_attempts = policy.total_attempts() if policy else 4

        def route_after_reviewer(state: ParentState) -> str:
            if state.get("validator_passed"):
                return END
            if collector is not None and budget_exhausted(collector.trace):
                return END
            if state.get("retry_count", 0) >= _max_attempts:
                return END
            return "executor"

        # ── Assemble parent graph ────────────────────────────────────────
        builder = StateGraph(ParentState)
        builder.add_node("planner", planner_wrapper)
        builder.add_node("executor", executor_wrapper)
        builder.add_node("reviewer", reviewer_wrapper)

        builder.add_edge(START, "planner")
        builder.add_edge("planner", "executor")
        builder.add_edge("executor", "reviewer")
        builder.add_conditional_edges("reviewer", route_after_reviewer)

        checkpointer = InMemorySaver()
        return builder.compile(checkpointer=checkpointer)

    # ── Core agent runner ──────────────────────────────────────────────────

    @staticmethod
    def _langsmith_enabled() -> bool:
        return os.environ.get("LANGCHAIN_TRACING_V2", "").lower() == "true" and bool(
            os.environ.get("LANGSMITH_API_KEY", "")
        )

    async def _run_agent(
        self,
        stage_name: str,
        prompt: str,
        system_msg: str | None,
        tools: list,
        collector: ObservationCollector,
        context: StageContext,
        policy: RetryPolicy,
        progress: ProgressReporter,
    ) -> tuple[int, bool]:
        """Stream the parent StateGraph (with three subgraph nodes) for one SDLC stage."""
        self._last_langsmith_run_id = None

        # Build parent graph with collector closure for token recording
        graph = self._build_graph(
            self._llm, tools, collector=collector, policy=policy, progress=progress,
            budget=context.max_iterations,
        )

        collector.record_message("user", prompt)

        run_id = uuid.uuid4()
        lf_cb = get_langchain_callback()
        config: RunnableConfig = {
            "run_id": run_id,
            "run_name": f"desmet-langgraph-{stage_name}",
            "configurable": {"thread_id": str(uuid.uuid4())},
        }
        if lf_cb is not None:
            config["callbacks"] = [lf_cb]

        initial_state: ParentState = {
            "prompt": prompt,
            "system_msg": system_msg,
            "plan": "",
            "plan_obj": None,
            "stage": stage_name,
            "workspace": str(context.workspace),
            "retry_count": 0,
            "validator_passed": False,
            "last_validator_feedback": "",
            "iterations": 0,
        }

        iteration = 0
        # Tracks whether ANY executor cycle reported a passing validator.
        # If True, exhausting the iteration budget afterwards must NOT
        # flip success to failure (the work is already done).
        validation_succeeded = False
        final_state: dict[str, Any] = {}

        # Wrap the parent stream too: planner and reviewer subgraphs are
        # invoked from this loop and a slow LLM call inside either of
        # them produces no chunk for the duration.  The executor stream
        # is wrapped separately inside executor_wrapper().
        parent_base = graph.astream(initial_state, config=config, stream_mode="updates")
        async for chunk in _aiter_with_heartbeat(parent_base, stage_name, progress):
            iteration += 1

            for node_name, node_update in chunk.items():
                if isinstance(node_update, dict):
                    final_state.update(node_update)

                # Executor validator outcome (reported by executor_wrapper)
                if node_name == "executor" and isinstance(node_update, dict):
                    passed = node_update.get("validator_passed", False)
                    retry = node_update.get("retry_count", 0)
                    if passed:
                        validation_succeeded = True
                        progress.validation_passed()
                    else:
                        _, feedback = policy.validate()
                        progress.validation_failed(retry, policy.total_attempts(), feedback)

            # The shared LLM-call budget (enforced inside the wrappers) ends
            # the stage; ``iterations`` is not the same unit, so it no
            # longer cuts the run short.
            if not validation_succeeded and budget_exhausted(collector.trace):
                break

        collector.mark_iterations(final_state.get("iterations", iteration))
        collector.trace.final_state = final_state
        self._last_langsmith_run_id = str(run_id) if self._langsmith_enabled() else None

        # Final success requires the workspace to actually pass validation.
        # validation_succeeded covers the case where it passed mid-run; a
        # final policy.validate() catches the case where the workspace was
        # made valid late (e.g. inside the last executor cycle that we
        # broke out of).
        if validation_succeeded:
            success = True
        else:
            success, _ = policy.validate()
        return iteration, success

    # ── SDLC stage override (attaches LangSmith run ID) ───────────────────

    async def _execute_stage(self, stage_name, prompt_fn, result_cls, context):
        result = await super()._execute_stage(stage_name, prompt_fn, result_cls, context)
        result.langsmith_run_id = self._last_langsmith_run_id
        return result

    # ── Metadata ──────────────────────────────────────────────────────────

    def get_observability_info(self) -> dict[str, Any]:
        return {
            "has_tracing": True,
            "has_step_through": True,
            "has_replay": True,
            "has_state_inspection": True,
            "has_checkpointing": True,
            "has_memory_inspection": False,
            "trace_format": "LangSmith",
            "notes": (
                "Three compiled subgraphs (planner/executor/reviewer) with InMemorySaver "
                "checkpointing. Full graph-node tracing via LangSmith (LANGCHAIN_TRACING_V2=true required)."
            ),
        }

    def get_failure_handling_info(self) -> dict[str, Any]:
        return {
            "has_checkpointing": True,
            "has_auto_recovery": True,
            "has_graceful_degradation": True,
            "supports_human_handoff": False,
            "is_idempotent": True,
            "notes": (
                "Subgraph architecture with InMemorySaver checkpointing. "
                "Executor retry loop: up to 3 retries per stage before graceful exit."
            ),
        }
