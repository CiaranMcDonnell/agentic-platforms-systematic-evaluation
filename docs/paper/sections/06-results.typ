#import "../figures/results-tables.typ": effort-table, profile-table, agreement-table
#import "../figures/results-charts.typ": range-chart, fmt-count
#let summary = json("../data/summary.json")

= Results <sec-results>

The reported dataset is 45 executions of US-001: five platforms × three models × three repeats, at a total API cost of \$32.35. Every number below is computed from the exported executions (@sec-setup); tables and figures read the same summary file the artifact ships.

== Every platform completes the pipeline

All 180 stages passed, every deployment answered its health check, and the platforms' own test suites passed in all 45 workspaces; no stage reached its wall-clock cap. The hidden acceptance tests confirm the output rather than the agent's account of it: 176 of 180 criteria were met, and the test counts each agent reported from its own last `pytest` run matched the harness's independent run in 43 of 45 executions. This answers RQ1 for the programmatic platforms: five orchestration models ran one pipeline behind one adapter contract and produced comparable per-stage measurements under three different models.

Correctness did not separate the platforms. Under Sonnet~5.5 and GPT-5.6 Terra every platform met every criterion in every repeat. All four misses occurred under Gemini~3.8 Flash and all on the same criterion, the parameter's type hint (AC-001-1): the prompt asks for `email: str` but also requires non-string inputs to return `False`, and Gemini resolved the tension with `email: Any`. The misses fall on OpenAI Agents SDK (3 of 3) and CrewAI (1), none on LangGraph, Microsoft Agent Framework or Google ADK; with three repeats per cell this split is not evidence of a framework effect, and on a basic task correctness is a property of the model.

== The framework sets cost and time

#figure(
  scope: "parent",
  placement: top,
  effort-table(summary),
  caption: [US-001: median cost, wall-clock time and LLM calls per execution, three repeats per cell. Lowest per column in bold.],
) <tab-results>

What the platforms did differ on is how much it cost to get there (@tab-results). With the model fixed, Microsoft Agent Framework (MAF) cost 11.6× as much as OpenAI Agents SDK under Gemini, 6.2× under Sonnet and 6.9× under Terra, and took 1.9--3.0× as long; it consumed 8--13× the tokens. OpenAI Agents SDK was the cheapest and fastest platform under every model.

The ordering is a property of the platforms rather than of a model. Ranking the five platforms by their median within each model, the three models agree closely on every efficiency metric (@tab-agreement): Kendall's $W = 0.82$ for cost and tokens, $0.87$ for wall-clock time and $0.97$ for LLM calls, with Friedman $p = 0.043$, $0.034$ and $0.020$ respectively (chi-square approximation, coarse at three models). On mean cost rank the order is OpenAI Agents SDK < Google ADK < CrewAI < LangGraph < MAF; the first and last places are the same under every model, and the middle three trade places between models.

#figure(
  scope: "parent",
  placement: top,
  agreement-table(summary),
  caption: [Agreement of the platform ranking across the three models: Kendall's W with the Friedman test (five platforms, three models).],
) <tab-agreement>

== Context per call explains the spread

#figure(
  range-chart(summary, "prompt_tokens_per_call", fmt: fmt-count),
  caption: [Prompt tokens per LLM call: median (filled), range and each repeat (hollow), per platform and model.],
) <fig-ppc>

MAF makes more LLM calls than OpenAI Agents SDK (2.3--3.1×), but the larger factor is how much each call carries (@fig-ppc): a median of 15.1k, 16.7k and 7.9k prompt tokens per call under Gemini, Sonnet and Terra, against 2.2--5.6k for every other platform. The Magentic manager sends the accumulated conversation with each planning and progress-ledger call, so call count and context size multiply. The cost is spread over all four stages (no stage above 34% of MAF's total under any model), which points to a per-call overhead rather than one runaway stage. This sharpens the earlier observation that conversation-history policy, rather than architectural category, predicts cost: CrewAI, also a multi-agent framework, is third on mean cost rank, just behind Google ADK, at 2.6--5.2k tokens per call.

== Framework constants and model effects

#figure(
  scope: "parent",
  placement: top,
  profile-table(summary),
  caption: [Framework profile across the three models. Ranks: mean over models of each platform's rank by median (1 = lowest). Tool calls per LLM call, peak memory and redundant-call rate: range of the per-model medians. Criteria met and call-limit stages: totals over all nine executions.],
) <tab-profile>

Varying the model while holding the framework fixed separates signals that belong to the framework from those that follow the model (@tab-profile). Three are framework constants. Google ADK's peak memory is 641--698~MB under every model, about twice that of the other runtimes (241--335~MB). MAF dispatches the fewest tools per LLM call under every model (0.71--0.89), because the manager's own calls never call tools. OpenAI Agents SDK has the lowest redundant-tool-call rate under every model (rtc~=~0.00--0.03; LangGraph ties it under Terra), while CrewAI's reaches 0.38 under Gemini; the one CrewAI stage stopped by the 50-call budget is in that cell.

Other signals follow the model. Sonnet and Terra request several tools per response (up to 2.1 tool calls per LLM call under Terra) where Gemini issues about one, and they finish in roughly half the time (median 284~s and 280~s against 517~s). Repeat-to-repeat variation is also model-dependent: the coefficient of variation of cost is 2--8% under Sonnet, 3--23% under Terra and 8--43% under Gemini. Per-token price does not predict per-task cost: Gemini is the cheapest model per token, yet Terra completed the 15 executions for less (\$8.13 against \$9.97; Sonnet \$14.25), because Gemini made more, smaller calls.

== Robustness events

The harness's guards were exercised but did not decide any outcome. Gemini rejected one MAF manager call outright, because the tool calls and tool responses in the history MAF sent did not pair up; MAF reset its plan and the stage passed. One Terra call under MAF exceeded the 180~s per-call deadline and was re-sent successfully. Three stages (Gemini: CrewAI once and MAF twice, all in testing) were stopped by the 50-call budget and still passed. Five Sonnet executions failed at workspace setup through a host-side harness fault, before any agent ran; they were re-run after the fix and are excluded from the dataset. The Google ADK cells and one Gemini MAF execution were also re-run, for the reasons given in @sec-setup.

== Findings

*F1. Platform choice moves cost by 6--12× and time by 2--3× on identical work, at equal correctness, and the ranking holds across models* ($W >= 0.82$). (RQ2)

*F2. Context per call, not call count, drives the spread.* MAF's manager sends 2--6× the context of other platforms with each call; conversation-history policy remains the better predictor of cost than architectural category. (RQ2)

*F3. Holding the framework fixed while varying the model separates framework constants* (ADK's memory footprint, MAF's tool dispatch, OpenAI Agents SDK's near-zero rtc) *from model effects* (tool parallelism, speed, run-to-run variance). (RQ1, RQ2)

*F4. On a basic task, correctness is a property of the model.* Every platform reached full marks under two of three models; all misses were one criterion under one model. (RQ2)

*F5. Per-token price is a poor guide to per-task cost.* The model with the lowest token price was not the cheapest per task. (RQ2)
