"""
Google ADK Platform Adapter — SequentialAgent + LoopAgent orchestration.

Architecture:
  SequentialAgent: planner → LoopAgent[executor ⇄ reviewer] → validation
  Planner uses structured output (output_schema=ImplementationPlan).
  LoopAgent provides native retry via exit_loop tool.
  Callbacks capture per-call token/tool usage for ObservationCollector.
"""

from __future__ import annotations

import logging
import time
from typing import Any

# ADK's ``inject_session_state`` rewrites any ``{name}`` in an agent
# ``instruction`` as a session-state lookup (regex ``r'{+[^{}]*}+'`` + a
# Python-identifier check).  If *name* is a valid identifier and absent
# from state, ADK raises ``KeyError("Context variable not found: `name`.")``
# and the whole pipeline aborts.  Our prompts routinely contain literal
# ``{PORT}``, ``{"host": ...}``, and mermaid ``class Foo { … }`` blocks,
# so every curly-brace identifier has to be neutralised before being
# handed to ``Agent(instruction=…)``.
#
# The escape works by injecting a zero-width space inside the braces.
# ADK still matches the sequence, but ``var_name.isidentifier()`` returns
# ``False`` because ``\u200b`` is a Cf format char — so the match is
# returned verbatim instead of triggering a state lookup.  The ZWSP is
# invisible to the LLM reader.
_ADK_BRACE_SENTINEL = "\u200b"
def escape_adk_template(text: str) -> str:
    """Neutralise curly-brace state-variable lookups inside ADK instructions.

    ADK's inject_session_state regex is ``r'{+[^{}]*}+'`` plus an
    ``isidentifier()`` check on the stripped body. We insert a zero-width
    space immediately after every '{' and immediately before every '}' so
    the stripped body always contains a ZWSP, which fails
    ``isidentifier()`` and is therefore returned verbatim by ADK instead
    of triggering a state lookup.

    Idempotent: a '{' already followed by the sentinel is left alone.
    """
    if not text or "{" not in text:
        return text

    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        c = text[i]
        if c == "{":
            out.append(c)
            # Idempotency: skip if already followed by sentinel.
            if i + 1 < n and text[i + 1] == _ADK_BRACE_SENTINEL:
                out.append(_ADK_BRACE_SENTINEL)
                i += 2
                continue
            out.append(_ADK_BRACE_SENTINEL)
        elif c == "}":
            # Idempotency: skip if already preceded by sentinel.
            if out and out[-1] != _ADK_BRACE_SENTINEL:
                out.append(_ADK_BRACE_SENTINEL)
            out.append(c)
        else:
            out.append(c)
        i += 1
    return "".join(out)

from desmet.adapters._shared.budget import mark_budget_exhausted, remaining_llm_calls
from desmet.adapters._shared.base import ToolAgentAdapter
from desmet.adapters._shared.observation import ObservationCollector
from desmet.adapters._shared.planning import (
    ImplementationPlan,
    build_executor_instructions,
    format_plan_text,
    parse_plan_text,
)
from desmet.adapters._shared.prompts import get_stage_persona, get_sub_persona
from desmet.adapters._shared.retry import ProgressReporter, RetryPolicy
from desmet.adapters._shared.tools import ToolFormat, split_tools
from desmet.adapters.registry import load_platform_info
from desmet.harness.context import StageContext
from desmet.harness.models import PlatformInfo
from desmet.llm_config import Provider
from desmet.llm_config import get_config as get_llm_config

_log = logging.getLogger(__name__)

_FUNCTION_CALL_ARG_LEN = 60


def _event_function_call_text(event: Any) -> str | None:
    """Summarise the function calls on an ADK event as ``name(k=v, ...)``.

    Executor and reviewer turns in ADK often consist only of function-call
    events with no text part. Recording them keeps the agent visible in the
    local trace instead of leaving the whole turn unattributed.
    """
    getter = getattr(event, "get_function_calls", None)
    if getter is None:
        return None
    try:
        calls = list(getter() or [])
    except Exception:  # pragma: no cover — defensive against SDK changes
        return None
    if not calls:
        return None
    parts: list[str] = []
    for call in calls:
        name = getattr(call, "name", "") or "tool"
        args = getattr(call, "args", None) or {}
        rendered = ", ".join(
            f"{k}={str(v)[:_FUNCTION_CALL_ARG_LEN]}" for k, v in (args.items() if isinstance(args, dict) else [])
        )
        parts.append(f"{name}({rendered})")
    return "; ".join(parts)



_DEADLINE_LITELLM: Any = None


def _deadline_litellm_class(lite_llm_cls: Any) -> Any:
    """LiteLlm subclass whose model calls run under the total-time deadline.

    The other platforms get the cap on their OpenAI-SDK HTTP client
    (deadline.py); ADK calls LiteLLM, so the same rule (abandon a call past
    the deadline, re-send it once) wraps ``generate_content_async`` here.
    Built lazily so this module imports without google-adk installed.
    """
    global _DEADLINE_LITELLM
    if _DEADLINE_LITELLM is None:
        from pydantic import PrivateAttr

        from desmet.adapters._shared.deadline import deadline_agen

        class DeadlineLiteLlm(lite_llm_cls):  # type: ignore[misc, valid-type]
            _desmet_deadline: tuple[float, int] = PrivateAttr(default=(180.0, 1))

            def __init__(self, *, _deadline: tuple[float, int], **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self._desmet_deadline = _deadline

            async def generate_content_async(self, llm_request, stream=False):
                deadline, retries = self._desmet_deadline
                parent = super().generate_content_async
                async for response in deadline_agen(
                    lambda: parent(llm_request, stream=stream), deadline, retries,
                ):
                    yield response

        _DEADLINE_LITELLM = DeadlineLiteLlm
    return _DEADLINE_LITELLM


class GoogleADKAdapter(ToolAgentAdapter):
    """Google ADK adapter using SequentialAgent + LoopAgent orchestration."""

    TOOL_FORMAT = ToolFormat.GOOGLE_ADK

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        # str for native Gemini, LiteLlm wrapper for everything else.
        self._model_id: Any = None
        self._model_name: str | None = None
        self._timeout_seconds: float = 120.0

    @property
    def platform_info(self) -> PlatformInfo:
        info = load_platform_info("google_adk")
        info.version = self._get_version()
        return info

    def _get_version(self) -> str:
        try:
            import google.adk

            return getattr(google.adk, "__version__", "unknown")
        except ImportError:
            return "not installed"

    def _get_model_name(self) -> str | None:
        return self._model_name

    def _resolve_model_id(self, cfg) -> Any:
        """Build the model value for ADK agents.

        Gemini models pass through as bare strings (ADK has native
        support).  Everything else is wrapped in ``LiteLlm`` — ADK only
        routes non-Gemini through LiteLLM when the ``BaseLlm`` instance
        is provided explicitly; a bare ``provider/model`` string isn't
        recognised.  Requires ``google-adk[extensions]``.
        """
        if cfg.provider == Provider.GOOGLE:
            return cfg.model
        from google.adk.models.lite_llm import LiteLlm

        prefix_map = {
            Provider.OPENAI: "openai",
            Provider.OPENROUTER: "openrouter",
            Provider.ANTHROPIC: "anthropic",
        }
        prefix = prefix_map.get(cfg.provider, "openai")
        # LiteLLM drops GenerateContentConfig.http_options, so the per-call
        # timeout must go to LiteLlm itself (forwarded to acompletion);
        # otherwise litellm's 600 s default applies. num_retries pins
        # LiteLLM-level retries to the same value as the other adapters'
        # SDK clients, whatever the litellm version's default.
        return _deadline_litellm_class(LiteLlm)(
            model=f"{prefix}/{cfg.model}",
            timeout=cfg.timeout_seconds,
            num_retries=cfg.max_retries,
            _deadline=(cfg.call_deadline_seconds, cfg.deadline_retries),
        )

    async def initialize(self) -> None:
        try:
            from google.adk.agents import (  # noqa: F401
                Agent,  # noqa: F401
                LoopAgent,
                SequentialAgent,
            )
            from google.adk.runners import Runner  # noqa: F401

            cfg = get_llm_config(model=self.config.get("model"))
            self._model_id = self._resolve_model_id(cfg)
            self._model_name = cfg.model
            self._timeout_seconds = cfg.timeout_seconds
            self._initialized = True
        except ImportError as e:
            raise RuntimeError(
                f"Failed to import Google ADK: {e}. "
                'Install with: uv pip install "google-adk[extensions]"'
            )
        except Exception as e:
            raise RuntimeError(f"Failed to initialize Google ADK: {e}")

    async def shutdown(self) -> None:
        self._model_id = None
        self._model_name = None
        self._initialized = False

    async def health_check(self) -> bool:
        if not self._initialized or self._model_id is None:
            return False
        try:
            from google.adk.agents import Agent
            from google.adk.runners import Runner
            from google.adk.sessions import InMemorySessionService
            from google.genai import types

            agent = Agent(
                name="health_check",
                model=self._model_id,
                instruction="Respond with 'ok'.",
            )
            runner = Runner(
                app_name="desmet_health",
                agent=agent,
                session_service=InMemorySessionService(),
            )
            session = await runner.session_service.create_session(
                app_name="desmet_health",
                user_id="health",
            )
            async for event in runner.run_async(
                user_id="health",
                session_id=session.id,
                new_message=types.Content(
                    role="user",
                    parts=[types.Part(text="Say 'ok'")],
                ),
            ):
                if event.is_final_response() and event.content:
                    return True
            return False
        except Exception:
            return False

    async def _run_planner(
        self,
        stage_name: str,
        prompt: str,
        collector: ObservationCollector,
        progress: ProgressReporter,
        temperature: float = 0.0,
    ) -> ImplementationPlan:
        """Run planner agent with structured output, falling back to text parsing.

        Returns an ImplementationPlan. Records planner messages and usage
        via the collector.
        """
        from google.adk.agents import Agent
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types

        planner_persona = get_sub_persona("planner")

        # Try structured output first.
        # The planner runs in its own Runner/Session because output_schema
        # disables tool use in ADK — so it cannot share a SequentialAgent
        # with tool-using agents.  The plan is extracted from session state
        # and injected into the executor via build_executor_instructions().
        plan: ImplementationPlan | None = None
        plan_source = "structured"
        try:
            planner = Agent(
                name=f"desmet_{stage_name}_planner",
                model=self._model_id,
                instruction=escape_adk_template(planner_persona.backstory),
                output_schema=ImplementationPlan,
                output_key="plan",  # ADK stores validated output in session.state["plan"]
                # ADK rejects output_schema alongside agent transfers — set
                # these explicitly to silence ADK's auto-correct warning.
                disallow_transfer_to_parent=True,
                disallow_transfer_to_peers=True,
                generate_content_config=types.GenerateContentConfig(
                    temperature=temperature,
                ),
            )
            session_svc = InMemorySessionService()
            runner = Runner(
                app_name="desmet_planner",
                agent=planner,
                session_service=session_svc,
            )
            session = await session_svc.create_session(
                app_name="desmet_planner",
                user_id="eval",
            )

            t0 = time.monotonic()
            async for event in runner.run_async(
                user_id="eval",
                session_id=session.id,
                new_message=types.Content(
                    role="user",
                    parts=[types.Part(text=prompt)],
                ),
            ):
                if event.content and event.content.parts:
                    text = "".join(
                        p.text for p in event.content.parts if hasattr(p, "text") and p.text
                    )
                    if text:
                        collector.record_message(
                            "assistant",
                            text,
                            metadata={"agent": "planner"},
                        )
                # Extract usage from event
                usage = getattr(event, "usage_metadata", None)
                if usage:
                    collector.record_llm_response(raw_usage=usage)

            duration_ms = (time.monotonic() - t0) * 1000
            collector.record_llm_response(raw_usage=None, duration_ms=duration_ms)

            # Extract plan from session state.  ``create_session`` returns a
            # deep copy, so the local ``session`` never sees the runner's
            # writes — re-fetch the stored session to read ``output_key``.
            stored = await session_svc.get_session(
                app_name="desmet_planner",
                user_id="eval",
                session_id=session.id,
            )
            plan_data = stored.state.get("plan") if stored is not None else None
            if isinstance(plan_data, ImplementationPlan):
                plan = plan_data
            elif isinstance(plan_data, dict):
                plan = ImplementationPlan.model_validate(plan_data)
            elif isinstance(plan_data, str):
                try:
                    plan = ImplementationPlan.model_validate_json(plan_data)
                except (ValueError, TypeError) as exc:
                    _log.warning(
                        "Structured plan JSON invalid; falling back to free-text parse: %s",
                        exc,
                    )
                    plan = parse_plan_text(plan_data)
                    plan_source = "freetext"
        except (NotImplementedError, TypeError, ValueError) as exc:
            # Known provider/model incompatibilities with structured output.
            _log.warning("Structured planner unavailable; falling back to free-text: %s", exc)
            plan_source = "freetext"
        except Exception as exc:  # noqa: BLE001 — we want to record, not suppress
            # Unexpected failure — record to trace.errors so the run is auditable.
            _log.warning("Structured planner failed unexpectedly: %s", exc)
            collector.trace.errors.append(
                f"planner_structured_failed: {type(exc).__name__}: {exc}"
            )
            plan_source = "fallback_error"

        # Fallback: free-text planning
        if plan is None:
            try:
                planner = Agent(
                    name=f"desmet_{stage_name}_planner_fallback",
                    model=self._model_id,
                    instruction=escape_adk_template(
                        f"{planner_persona.backstory}\n\n"
                        "Produce a numbered implementation plan listing steps, "
                        "files to create, and files to modify."
                    ),
                    generate_content_config=types.GenerateContentConfig(
                        temperature=temperature,
                    ),
                )
                session_svc = InMemorySessionService()
                runner = Runner(
                    app_name="desmet_planner_fallback",
                    agent=planner,
                    session_service=session_svc,
                )
                session = await session_svc.create_session(
                    app_name="desmet_planner_fallback",
                    user_id="eval",
                )

                plan_text = ""
                t0 = time.monotonic()
                async for event in runner.run_async(
                    user_id="eval",
                    session_id=session.id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part(text=prompt)],
                    ),
                ):
                    if event.content and event.content.parts:
                        text = "".join(
                            p.text for p in event.content.parts if hasattr(p, "text") and p.text
                        )
                        if text:
                            plan_text += text
                            collector.record_message(
                                "assistant",
                                text,
                                metadata={"agent": "planner"},
                            )
                    # Count the fallback call like the structured path does:
                    # tokens, cost and the shared LLM-call budget.
                    usage = getattr(event, "usage_metadata", None)
                    if usage:
                        collector.record_llm_response(raw_usage=usage)

                duration_ms = (time.monotonic() - t0) * 1000
                collector.record_llm_response(raw_usage=None, duration_ms=duration_ms)
                plan = parse_plan_text(plan_text)
                if plan_source == "structured":
                    plan_source = "freetext"
            except Exception as exc:  # noqa: BLE001 — we want to record, not suppress
                _log.warning("Free-text planner fallback failed; using stub plan: %s", exc)
                collector.trace.errors.append(
                    f"planner_freetext_failed: {type(exc).__name__}: {exc}"
                )
                plan = ImplementationPlan(
                    steps=["Execute the task as described"],
                    files_to_create=[],
                    files_to_modify=[],
                )
                plan_source = "fallback_stub"

        collector.trace.metadata["plan_source"] = plan_source
        progress.agent_status("planner", f"{len(plan.steps)} steps planned")
        return plan

    # ── Core agent runner ─────────────────────────────────────────────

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
        """Run SequentialAgent pipeline: planner → LoopAgent[executor, reviewer].

        Returns (total_iterations, success) where success is True iff the
        workspace passes validation at the end of the run.
        """
        from google.adk.agents import Agent, LoopAgent, RunConfig, SequentialAgent
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.adk.tools import exit_loop
        from google.genai import types

        total_iterations = 0

        collector.record_message("user", prompt)

        # ── Step 1: Planner ──────────────────────────────────────────────
        plan = await self._run_planner(
            stage_name,
            prompt,
            collector,
            progress,
            temperature=context.temperature,
        )
        total_iterations += 1

        # ── Step 2: Build executor and reviewer agents ───────────────────
        executor_persona = get_stage_persona(stage_name)
        reviewer_persona = get_sub_persona("reviewer")

        executor_instructions = build_executor_instructions(
            executor_persona,
            plan,
            system_msg,
        )

        executor_tools, reviewer_tools = split_tools(tools, self.TOOL_FORMAT)

        # ADK HttpOptions.timeout is in milliseconds.  Convert from the
        # seconds-based LLMConfig so a hung Gemini call surfaces as a
        # transport error instead of waiting forever.
        #
        # No ``max_output_tokens``: it was the only adapter capping response
        # size (added for native-Gemini history growth), which changed how
        # ADK's token use was measured relative to the other frameworks.
        gen_config = types.GenerateContentConfig(
            temperature=context.temperature,
            http_options=types.HttpOptions(
                timeout=int(self._timeout_seconds * 1000),
            ),
        )

        # Callback closures for observation tracking.  ADK invokes these
        # with keyword-only arguments whose names are part of the contract
        # — renaming them (e.g. llm_response → response) raises a
        # "unexpected keyword argument" TypeError at runtime.
        def _after_model_callback(*, callback_context, llm_response):
            """Record token usage from every LLM call."""
            usage = getattr(llm_response, "usage_metadata", None)
            if usage:
                collector.record_llm_response(raw_usage=usage)
            return None

        def _after_tool_callback(*, tool, args, tool_context, tool_response):
            """Record tool execution for observation."""
            tool_name = getattr(tool, "name", "") or getattr(tool, "__name__", "unknown")
            collector.record_tool_execution(
                tool_name, args, str(tool_response) if tool_response else ""
            )
            # Tool-role message tagged with the calling agent so the local
            # trace can attribute the call to an agent turn.
            tool_meta: dict[str, Any] = {"tool_name": tool_name}
            owner = getattr(tool_context, "agent_name", None)
            if owner:
                tool_meta["agent"] = str(owner)
            collector.record_message(
                "tool", str(tool_response)[:500] if tool_response else "", metadata=tool_meta
            )
            progress.tool_call(tool_name, args)
            return None

        executor_agent = Agent(
            name=f"desmet_{stage_name}_executor",
            model=self._model_id,
            instruction=escape_adk_template(executor_instructions),
            tools=executor_tools,
            generate_content_config=gen_config,
            after_model_callback=_after_model_callback,
            after_tool_callback=_after_tool_callback,
        )

        reviewer_agent = Agent(
            name=f"desmet_{stage_name}_reviewer",
            model=self._model_id,
            instruction=escape_adk_template(
                f"{reviewer_persona.backstory}\n\n"
                "After the executor finishes, inspect the workspace using "
                "the available tools and call check_completion to verify "
                "all artifacts are present.\n"
                "If check_completion reports VALIDATION PASSED, call exit_loop "
                "to signal completion.\n"
                "If validation fails, describe what is missing so the executor "
                "can fix it on the next iteration."
            ),
            # exit_loop sets tool_context.actions.escalate = True, which
            # tells LoopAgent to stop iterating — the ADK-native way to
            # signal "validation passed, no more executor→reviewer cycles."
            tools=reviewer_tools + [exit_loop],
            generate_content_config=gen_config,
            after_model_callback=_after_model_callback,
            after_tool_callback=_after_tool_callback,
        )

        # ── Step 3: Build LoopAgent + SequentialAgent ────────────────────
        # Budget: planner consumed 1 iteration in its own Runner above.
        # Remaining budget goes to the executor⇄reviewer loop.
        loop_budget = max(3, context.max_iterations - 1)

        execute_loop = LoopAgent(
            name=f"desmet_{stage_name}_loop",
            max_iterations=loop_budget,
            sub_agents=[executor_agent, reviewer_agent],
        )

        pipeline = SequentialAgent(
            name=f"desmet_{stage_name}_pipeline",
            sub_agents=[execute_loop],
        )

        # ── Step 4: Stream events ────────────────────────────────────────
        session_svc = InMemorySessionService()
        runner = Runner(
            app_name=f"desmet_{stage_name}",
            agent=pipeline,
            session_service=session_svc,
        )
        session = await session_svc.create_session(
            app_name=f"desmet_{stage_name}",
            user_id="eval",
        )

        # Shared per-stage LLM-call budget (budget.py): ADK's own
        # RunConfig.max_llm_calls gets whatever the planner left.  It raises
        # LlmCallsLimitExceededError on the call after the limit.
        remaining = remaining_llm_calls(collector.trace, context.max_iterations)

        run_t0 = time.monotonic()
        if remaining <= 0:
            # The planner spent the whole budget: the loop may make no call
            # (max_llm_calls=max(1, remaining) allowed one over budget).
            mark_budget_exhausted(collector.trace)
            _log.info("ADK stage stopped: LLM-call budget exhausted")
        else:
            run_config = RunConfig(max_llm_calls=remaining)
            try:
                async for event in runner.run_async(
                    user_id="eval",
                    session_id=session.id,
                    new_message=types.Content(
                        role="user",
                        parts=[types.Part(text=prompt)],
                    ),
                    run_config=run_config,
                ):
                    author = getattr(event, "author", "") or ""

                    # Record text content (skip final response — recorded separately)
                    is_final = event.is_final_response()
                    if not is_final and event.content and event.content.parts:
                        text = "".join(
                            p.text for p in event.content.parts if hasattr(p, "text") and p.text
                        )
                        if text:
                            collector.record_message(
                                "assistant",
                                text,
                                metadata={"agent": author},
                            )
                        else:
                            # Tool-only turns carry no text; keep the author
                            # visible so the trace can be split into agent turns.
                            fc_text = _event_function_call_text(event)
                            if fc_text:
                                collector.record_message(
                                    "assistant",
                                    fc_text,
                                    metadata={"agent": author, "event": "function_call"},
                                )

                    # Count agent turns (not user messages)
                    if author and author != "user":
                        total_iterations += 1

                    # Record final response once
                    if is_final:
                        collector.record_message(
                            "assistant",
                            "".join(
                                p.text
                                for p in (event.content.parts if event.content else [])
                                if hasattr(p, "text") and p.text
                            )
                            or "(final)",
                            metadata={"event": "final_output"},
                        )

                    # No event-count break here: it counted every event
                    # (function calls and their responses too) against
                    # max_iterations, stopping ADK at roughly half the LLM calls
                    # other adapters get.  RunConfig enforces the shared budget.

            except Exception as e:
                if type(e).__name__ == "LlmCallsLimitExceededError":
                    mark_budget_exhausted(collector.trace)
                    _log.info("ADK stage stopped: LLM-call budget exhausted")
                else:
                    _log.warning("ADK pipeline error: %s", e)
                    collector.trace.errors.append(str(e))

        run_duration_ms = (time.monotonic() - run_t0) * 1000

        # Estimate LLM time (total minus tool time)
        tool_time = sum(tc.duration_ms for tc in collector.trace.tool_calls)
        llm_time_estimate = max(0.0, run_duration_ms - tool_time)
        collector.record_llm_response(raw_usage=None, duration_ms=llm_time_estimate)

        # ── Step 5: Final validation ─────────────────────────────────────
        # Final success requires the workspace to actually pass validation.
        # Same invariant as the other adapters: artifacts present == success,
        # regardless of iteration count.
        success, feedback = policy.validate()
        if success:
            progress.validation_passed()
        else:
            progress.validation_failed(1, 1, feedback)

        collector.mark_iterations(total_iterations)
        return total_iterations, success

    # ── Metadata ──────────────────────────────────────────────────────

    def get_observability_info(self) -> dict[str, Any]:
        return {
            "has_tracing": True,
            "has_step_through": False,
            "has_replay": True,
            "has_state_inspection": True,
            "has_memory_inspection": False,
            "trace_format": "Event stream",
            "notes": (
                "SequentialAgent pipeline: planner (structured output) → "
                "LoopAgent[executor ⇄ reviewer]. Event-driven streaming "
                "with after_model_callback for per-call token tracking. "
                "Session state carries plan between agents."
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
                "LoopAgent retry with exit_loop tool for native retry. "
                "RunConfig.max_llm_calls as iteration ceiling. "
                "Session state persists across loop iterations."
            ),
        }
