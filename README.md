# Systematic Evaluation of Agentic Platforms

A DESMET-based evaluation framework for comparing 9 agentic platforms across a standardized software development pipeline. All platforms run the same model against the same tasks, isolating what each framework contributes independently of LLM performance.

[![Read the paper](https://img.shields.io/badge/Read%20the%20paper-DESMET%20Agentic%20Platforms-blue?style=for-the-badge)](https://mcdonnell.io/DESMET_Agentic_Platforms)

## Platforms

| Category | Platforms |
|----------|-----------|
| Multi-Agent Frameworks | LangGraph, CrewAI, Microsoft Agent Framework |
| Agent SDK Runtimes | OpenAI Agents SDK, Google ADK |
| Visual / Workflow Platforms | Flowise, LangFlow, Dify, n8n |

## Pipeline

Each platform adapter implements a 5-stage SDLC pipeline:

| Stage | Name | Purpose |
|-------|------|---------|
| 1 | Story Loading | Load user stories and prepare evaluation context |
| 2 | Requirements Analysis | Analyse stories into structured requirements and UML diagrams |
| 3 | Code Generation | Implement the solution using platform-specific agents |
| 4 | Test Generation | Write and execute a test suite against generated code |
| 5 | Build & Deploy | Build the project and verify deployment readiness |

Scoring uses 6 rubric dimensions (0-3 scale) mapped to 4 cross-cutting evaluation dimensions (1-5 Likert): Pipeline Completeness, Efficiency, Orchestration, and Autonomy.

## Management Console

The console (`uv run desmet`) drives evaluation runs and shows their results. The screenshots below are from a full run of the five coded platforms on one model.

**Results overview** — rubric scores, rankings, completion rates and framework metrics for every platform in a run.

![Results overview](docs/screenshots/results-overview.png)

**Platform comparison** — hidden acceptance criteria per platform, and the spread across repeats.

![Platform comparison](docs/screenshots/comparison.png)

**Scoring** — a review queue of executions; each opens with its automatic rubric scores, the manual autonomy judgement and the execution trace.

![Scoring](docs/screenshots/scoring.png)

<details>
<summary>More screenshots: story detail, new run, platforms, dashboard</summary>

**Story detail** — every repeat of one story, per platform.

![Story detail](docs/screenshots/story-detail.png)

**New run** — pick platforms, stories, stages and the model.

![New benchmark run](docs/screenshots/new-run.png)

**Platforms** — adapter and Docker image status.

![Platforms](docs/screenshots/platforms.png)

**Dashboard** — platform, provider key and infrastructure status.

![Dashboard](docs/screenshots/dashboard.png)

</details>

## Project Structure

```
src/desmet/
    harness/             Evaluation engine (adapter ABC, runner, metrics, trace)
    adapters/            Platform adapters (one per platform)
    stages/              Pipeline stages (stage1_stories through stage5_deploy)
    webui/               Management Console (FastAPI + Svelte)
    dashboard/           Results dashboard (Plotly charts)
    cli.py               CLI entrypoint
    llm_config.py        Centralised LLM configuration
    observability.py     Langfuse tracing + structlog
    cost_calculator.py   Token cost estimation

config/                  Platform definitions (platforms.yaml), environment config
data/stories/            YAML user story definitions (basic/intermediate/advanced)
infrastructure/          Per-platform Dockerfiles, Docker Compose, base eval image
docs/report/             Academic report (Typst)
tests/                   Test suite
```

## Prerequisites

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** — Python package manager.
  - macOS/Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  - Windows (PowerShell): `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`
- **[bun](https://bun.sh/docs/installation)** — used to build the Svelte frontend bundled with the management console.
  - macOS/Linux: `curl -fsSL https://bun.sh/install | bash`
  - Windows (PowerShell): `powershell -c "irm bun.sh/install.ps1 | iex"`
- **Docker Engine** — used to isolate each platform adapter. Must be running before starting a benchmark run.
  - macOS/Windows: install [Docker Desktop](https://docs.docker.com/desktop/) and launch it before using the console.
  - Linux: install [Docker Engine](https://docs.docker.com/engine/install/) and ensure the `docker` service is active.

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/CiaranMcDonnell/agentic-platforms-systematic-evaluation.git
cd agentic-platforms-systematic-evaluation
```

### 2. Configure environment

Copy the example file and fill in at least your LLM provider key (`OPENAI_API_KEY` and/or `ANTHROPIC_API_KEY`):

```bash
cp .env.example .env
```

Most defaults work out of the box. The visual platforms, Langfuse self-hosting, and the SSH deploy target only need editing if you intend to use them.

### 3. Install Python dependencies

```bash
# Core dependencies only (harness, webui — no platform SDKs)
uv sync
```

Platform SDKs (LangGraph, CrewAI, Agent Framework, OpenAI Agents, Google ADK) are intentionally **not** installed at the host level — they are built into per-platform Docker images on first run to avoid dependency conflicts (see [Platform Isolation](#platform-isolation)).

### 4. Build the frontend

```bash
cd src/desmet/webui/frontend
bun install
bun run build
cd -
```

## Quick Start

```bash
# Launch the Management Console — drives evaluations, viewing results, and platform image builds
uv run desmet

# Run tests
uv run pytest
```

Open the console in a browser, pick a platform and story, and start a run. Per-platform Docker images are built on first use.

## Platform Isolation

Each SDK platform runs inside its own Docker container with only its dependencies installed. This avoids version conflicts between frameworks (e.g. incompatible opentelemetry pins across CrewAI, Agent Framework, and Google ADK).

Platform images are built automatically on first evaluation run, or manually via the webui. If no Docker image exists for a platform, the runner falls back to in-process execution.

Visual platforms (Flowise, Dify, n8n, LangFlow) run via Docker Compose — see `infrastructure/`.

## Adding a New Platform

1. Write an adapter extending `ToolAgentAdapter` (see `src/desmet/adapters/` for examples)
2. Add an entry to `config/platforms.yaml`
3. Add your framework's dependencies as an optional extra in `pyproject.toml`
4. Copy `infrastructure/Dockerfile.framework.example` and update the extra name

## Methodology

This project applies the DESMET methodology (Determining an Evaluation Method for Software Engineering Methods and Tools) to systematically compare agentic platforms using representative software engineering tasks.

## References

- Kitchenham, B., Linkman, S., & Law, D. (1997). DESMET: a methodology for evaluating software engineering methods and tools.
- Ferrari, A., Mazzanti, F., Basile, D., & ter Beek, M. H. (2021). Systematic evaluation and usability analysis of formal methods tools for railway signaling system design.
