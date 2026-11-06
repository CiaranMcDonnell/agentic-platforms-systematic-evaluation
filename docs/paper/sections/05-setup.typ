= Evaluation Setup <sec-setup>

== Platforms

The validation covers the five programmatic platforms in @tab-platforms: three multi-agent frameworks and two agent SDK runtimes. Adapters for three visual platforms (Flowise, LangFlow, n8n) are implemented to the point of building flows from the live component catalogue and authenticating, but end-to-end runs against them are outstanding; Dify @dify2024 is integrated only partially because, since v1.0, its LLM providers ship solely as marketplace plugins that resist unattended installation. Library versions are those installed in the platform images used for the reported runs.

#figure(
  table(
    columns: (1.25fr, 0.85fr, 1.9fr, 0.75fr),
    align: left,
    stroke: 0.4pt,
    inset: 3.5pt,
    table.header([*Platform*], [*Category*], [*Orchestration primitive used*], [*Version*]),
    [LangGraph @langchain2024langgraph], [Multi-agent], [Three compiled subgraphs (plan, execute with a tool node, review) with checkpointing], [1.1.7],
    [CrewAI @crewai2024], [Multi-agent], [Sequential `Crew` of role agents; `check_completion` termination tool], [1.13.0],
    [Microsoft Agent Framework @microsoft2025agent_framework], [Multi-agent], [Magentic manager-driven team; 2 stalls, 2 resets], [1.0.1],
    [OpenAI Agents SDK @openai2025agents_sdk], [SDK runtime], [Three-agent handoff chain; reviewer output guardrail], [0.4.2],
    [Google ADK @google2025adk], [SDK runtime], [`SequentialAgent` → `LoopAgent` (executor, reviewer); `exit_loop`], [1.16.0],
  ),
  caption: [Platforms under evaluation and the native orchestration each adapter's `_run_agent` uses. Versions are those installed in the platform images of the reported runs.],
) <tab-platforms>

== Scenario

The reported runs use the basic scenario US-001, _Add email validation utility function_: a single-file task (`utils/validation.py`) with four acceptance criteria (correct signature and type hints; valid inputs accepted; invalid inputs rejected; edge cases handled), expressed as a user story, a prompt template, and a Gherkin feature file. It is deliberately minimal so that pipeline failures can be attributed to the framework rather than to task difficulty; every platform must nonetheless drive all four stages, including rendering a Mermaid diagram, running the test suite, and deploying to the remote host. Three further scenarios of intermediate and advanced complexity (an API endpoint, a full-stack feature, an authentication system) are defined and executable but not reported here. Acceptance-criteria coverage is treated as a control variable rather than a score: with the model held fixed within each comparison, similar coverage is expected and divergence would itself indicate a framework issue.

== Models, limits, and runs

Each platform runs US-001 under three models at temperature~0, all routed through OpenRouter: `gemini-3.8-flash`, `claude-sonnet-5.5` and `gpt-5.6-terra`. Google ADK reaches the model through LiteLLM; the other four use OpenAI-compatible clients. The model is therefore the only factor varied across a platform's runs, and the platform the only factor varied within a model.

Every stage is bounded in the same three ways on every platform: a wall-clock cap of 450~s (the scenario's 300~s budget × 1.5), a budget of 50 LLM calls enforced by one shared counter in every adapter, and a total-time deadline of 180~s per LLM call with one re-send, because providers keep slow requests alive with whitespace and so defeat the client's read timeout. The scoring budgets for _Efficiency_ remain 300~s, 100,000 tokens and \$0.50 per scenario (@sec-framework). Stage~4 deploys over SSH to a dedicated host on a per-run branch and probes the service with a health check. Costs are computed from the provider's list prices, snapshotted with each run; cache discounts are not modelled, so costs are at list price.

Each (platform, model) cell has three repeats, giving 45 executions, all recorded on one day. Each run's manifest records the git commit, the prompts hash, the image digests and the pricing snapshot. Three faults found after the first runs led to re-runs. Five Sonnet executions failed at workspace setup, before any agent ran, through a host-side fault in the harness: its baseline commit inherited the host's interactive commit signing, which blocked; they were re-run after the fix and are excluded. The Google ADK adapter read the structured plan from a copy of the ADK session, so every ADK stage also ran the free-text fallback planner, one extra paid call per stage; all nine ADK executions were re-run with a fix confined to that adapter. One Gemini MAF execution was replaced: a provider rate-limit error (HTTP 429) ended its testing stage after 50~s with no recorded tool calls, yet the stage passed on test files the previous stage had written. Apart from the ADK fix, the adapter code is identical across all reported runs. We report medians and ranges over the three repeats; the one inferential statistic is the agreement of the platform rankings across models (Kendall's W with the Friedman test), and no per-cell hypothesis tests are reported. Run identifiers are listed in the data-availability statement.
