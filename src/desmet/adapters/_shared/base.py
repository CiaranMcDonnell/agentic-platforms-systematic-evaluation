"""Shared base class for tool-based platform adapters.

Provides the ``_execute_stage`` template method and concrete implementations
of the four SDLC stage methods (``generate_requirements``, ``generate_code``,
``generate_tests``, ``build_and_deploy``).  Subclasses only need to implement
``_run_agent`` with their platform-specific agent execution logic.

This lives in the *adapters* package (not ``harness``) so it can import from
``_prompts``, ``_tools``, and ``_tracing`` without inverting the dependency
direction (``harness`` never imports from ``adapters``).
"""

from __future__ import annotations

from abc import abstractmethod

from desmet.adapters._shared.budget import llm_calls_used, usage_fallback
from desmet.adapters._shared.deadline import reset_deadline_hits
from desmet.adapters._shared.observation import ObservationCollector, ObservationRequirements
from desmet.adapters._shared.prompts import (
    build_codegen_prompt,
    build_deploy_prompt,
    build_requirements_prompt,
    build_system_message,
    build_testing_prompt,
)
from desmet.adapters._shared.retry import ProgressReporter, RetryPolicy
from desmet.adapters._shared.tools import (
    ToolFormat,
    create_tools,
    last_pytest_report,
    reset_loop_tracker,
    reset_pytest_report,
)
from desmet.adapters._shared.tracing import (
    build_stage_result,
    compute_framework_metrics,
    finish_trace,
    start_trace,
)
from desmet.adapters._shared.validation import audit_workspace, snapshot_workspace
from desmet.harness.adapter import BasePlatformAdapter
from desmet.harness.context import StageContext
from desmet.harness.results import (
    CodeResult,
    DeployResult,
    RequirementsResult,
    StageResult,
    TestResult,
)


def _reported_tests(result_cls: type[StageResult]) -> dict[str, int | None]:
    """The agent's own last pytest counts, for the testing stage only."""
    if not issubclass(result_cls, TestResult):
        return {}
    report = last_pytest_report()
    run, passed, failed = report if report is not None else (None, None, None)
    return {"tests_run": run, "tests_passed": passed, "tests_failed": failed}


class ToolAgentAdapter(BasePlatformAdapter):
    """Intermediate base for adapters that use the shared tool/prompt/trace pipeline.

    Subclasses must set ``TOOL_FORMAT`` and implement ``_run_agent``.
    The four SDLC stage methods and the ``_execute_stage`` template are
    provided here so that concrete adapters don't need to duplicate them.
    """

    TOOL_FORMAT: ToolFormat
    max_retries: int = 3

    @abstractmethod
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
        """Run the platform-specific agent for one SDLC stage.

        Records observation data via *collector*.  Uses *policy* for retry
        parameters and validation, *progress* for standardized progress
        reporting.  The caller (``_execute_stage``) creates all three and
        seals the collector after this method returns.

        Returns ``(iterations, success)`` where *success* is ``True`` only
        if the workspace passes ``policy.validate()`` at the end of the run.
        Adapters should call ``policy.validate()`` themselves to determine
        the final success state — exhausting the retry budget without a
        passing validator MUST return ``success=False``.
        """
        ...

    def observation_requirements(self) -> ObservationRequirements:
        """Override to adjust completeness requirements per adapter."""
        return ObservationRequirements()

    def _get_model_name(self) -> str | None:
        """Override to provide the model name for usage recording."""
        return None

    # ── Template method ──────────────────────────────────────────────────

    async def _execute_stage(
        self,
        stage_name: str,
        prompt_fn,
        result_cls: type[StageResult],
        context: StageContext,
    ) -> StageResult:
        """Shared template: build prompt → create tools → run agent → build result."""
        import logging

        reset_loop_tracker()
        reset_pytest_report()
        reset_deadline_hits()
        trace = start_trace()
        workspace_before = snapshot_workspace(str(context.workspace))
        try:
            if stage_name == "codegen":
                prior = context.get_prior_result("requirements")
                prompt = prompt_fn(context.story, prior_requirements=prior)
            else:
                prompt = prompt_fn(context.story)
            system_msg = build_system_message(context.story)
            tools = create_tools(
                context.workspace,
                context.allowed_tools,
                fmt=self.TOOL_FORMAT,
                platform_id=context.platform_id,
                story_id=context.story.id,
                stage_name=stage_name,
            )
            collector = ObservationCollector(
                trace,
                model=self._get_model_name(),
                requirements=self.observation_requirements(),
            )
            policy = RetryPolicy(
                max_retries=self.max_retries,
                stage_name=stage_name,
                workspace=context.workspace,
            )
            progress = ProgressReporter(
                callback=context.progress_callback,
                collector=collector,
            )
            native_iterations, success = await self._run_agent(
                stage_name,
                prompt,
                system_msg,
                tools,
                collector,
                context,
                policy,
                progress,
            )
            # One unit for every code adapter: LLM calls (the same counter
            # that drives the per-stage budget).  Adapters mark their own
            # loop count on the collector; replace it so iteration_ratio
            # shares the unit.  The native count is kept as a metric.
            # Unknown (None) when usage arrived only as an aggregate.
            iterations = None if usage_fallback(trace) else llm_calls_used(trace)
            if iterations is not None:
                collector.mark_iterations(iterations - trace.total_iterations)
            warnings = collector.seal()
            if warnings:
                log = logging.getLogger(f"desmet.adapters.{self.platform_info.id}")
                for w in warnings:
                    log.warning(
                        "Observation gap [%s/%s]: %s",
                        self.platform_info.id,
                        stage_name,
                        w,
                    )
            fm = compute_framework_metrics(trace, context.max_iterations)
            fm["native_iterations"] = native_iterations

            # Post-stage scope audit
            baseline_files = set(context.metadata.get("baseline_files", []))
            scope_warnings = audit_workspace(
                stage_name,
                str(context.workspace),
                baseline_files,
            )
            if scope_warnings:
                log = logging.getLogger(f"desmet.adapters.{self.platform_info.id}")
                for sw in scope_warnings:
                    log.warning(
                        "Stage scope [%s/%s]: %s",
                        self.platform_info.id,
                        stage_name,
                        sw,
                    )

            return build_stage_result(
                result_cls,
                self.platform_info.id,
                stage_name,
                trace,
                success=success,
                iterations=iterations,
                framework_metrics=fm,
                workspace_changed=(
                    snapshot_workspace(str(context.workspace)) != workspace_before
                ),
                **_reported_tests(result_cls),
            )
        except Exception as e:
            finish_trace(trace, error=str(e))
            # Same unit as the success path: LLM calls recorded before the
            # failure.  Don't discard real trace data on error.
            iterations = None if usage_fallback(trace) else llm_calls_used(trace)
            if iterations is not None:
                trace.total_iterations = iterations
            # Keep llm_calls / budget flags in the execution aggregate;
            # the adapter raised, so it never reported a native count.
            fm = compute_framework_metrics(trace, context.max_iterations)
            fm["native_iterations"] = None
            return build_stage_result(
                result_cls,
                self.platform_info.id,
                stage_name,
                trace,
                success=False,
                iterations=iterations,
                error_message=str(e),
                framework_metrics=fm,
                **_reported_tests(result_cls),
            )

    # ── Concrete SDLC stage methods ──────────────────────────────────────

    async def generate_requirements(self, context: StageContext) -> RequirementsResult:
        return await self._execute_stage(
            "requirements", build_requirements_prompt, RequirementsResult, context
        )

    async def generate_code(self, context: StageContext) -> CodeResult:
        return await self._execute_stage("codegen", build_codegen_prompt, CodeResult, context)

    async def generate_tests(self, context: StageContext) -> TestResult:
        return await self._execute_stage("testing", build_testing_prompt, TestResult, context)

    async def build_and_deploy(self, context: StageContext) -> DeployResult:
        return await self._execute_stage("deploy", build_deploy_prompt, DeployResult, context)
