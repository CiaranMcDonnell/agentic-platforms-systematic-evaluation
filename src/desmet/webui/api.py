"""
DESMET Web UI — FastAPI Backend

Provides REST endpoints and a WebSocket for:
  - Platform status & Docker service control
  - Story listing & filtering
  - Benchmark run configuration & execution
  - Live log streaming during runs
  - Dashboard: results overview, scoring, comparison, story detail, chart JSON
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from desmet.adapters.registry import (
    AdapterNotImplementedError,
    get_adapter,
    list_available_platforms,
)
from desmet.dashboard.charts import (
    bar_completion_rates,
    bar_dimension_comparison,
    bar_efficiency_breakdown,
    bar_platform_rankings,
    bar_story_comparison,
    heatmap_criteria,
    radar_dimensions,
    spread_by_platform,
)
from desmet.dashboard.data import (
    CATEGORY_COLOURS,
    SCORING_DIMENSIONS,
    SCORING_RUBRIC,
    SPREAD_METRICS,
    get_criteria_rates,
    get_dimension_scores_df,
    get_execution_frame,
    get_platform_colour,
    get_platform_colours,
    get_platform_ids,
    get_platform_summary_df,
    get_rubric_dim_averages,
    get_scoring_progress,
    get_scoring_queue,
    get_story_availability,
    get_story_metrics_df,
    is_story_scored,
    list_trace_files,
    list_traced_pairs,
    load_results_raw,
    load_trace,
    own_trace_file,
    pick_story,
    save_results,
    update_story_scores,
)
from desmet.harness.execution_model import build_from_langfuse, build_from_stage_file
from desmet.harness.graph import build_graph, build_timeline
from desmet.harness.loader import StoryLoadError, load_all_stories, resolve_baseline_dir
from desmet.harness.metrics import recompute_platform_likert_from_store
from desmet.harness.runner import EvaluationRunner, RunnerConfig
from desmet.harness.store import ResultStore
from desmet.harness.story import DifficultyLevel
from desmet.infra import (
    PLATFORM_CONTAINERS,
    PLATFORM_NAMES,
    PLATFORM_PACKAGES,
    cleanup_all_docker,
    compose_down,
    compose_up,
    get_config_status,
    get_container_status,
    get_docker_platform_statuses,
    get_infra_statuses,
    get_platform_statuses,
    is_package_importable,
)
from desmet.llm_config import get_config as get_llm_config
from desmet.webui.langfuse_client import (
    check_status as langfuse_check_status,
)
from desmet.webui.langfuse_client import (
    fetch_trace as langfuse_fetch_trace,
)
from desmet.webui.langfuse_client import (
    fetch_traces as langfuse_fetch_traces,
)
from desmet.webui.langsmith_client import (
    check_status as langsmith_check_status,
)
from desmet.webui.langsmith_client import (
    fetch_run_tree as langsmith_fetch_run_tree,
)

load_dotenv()

_result_store: ResultStore | None = None


def _get_result_store() -> ResultStore:
    global _result_store
    if _result_store is None:
        from desmet.dashboard.data import RESULTS_DIR
        _result_store = ResultStore(db_path=RESULTS_DIR / "desmet.duckdb")
    return _result_store


logger = logging.getLogger("desmet.webui")

_INFRA_DIR = Path(__file__).resolve().parents[3] / "infrastructure"


def _start_langfuse(log: logging.Logger) -> None:
    """Start Langfuse via docker-compose if not already running.

    Raises ``RuntimeError`` if Langfuse cannot be started — it is a core
    dependency for evaluation tracing.
    """
    try:
        probe = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", "desmet-langfuse-web"],
            capture_output=True, text=True, timeout=10,
        )
        if probe.returncode == 0 and "true" in probe.stdout.lower():
            log.info("Langfuse already running")
            return
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    log.info("Starting Langfuse...")
    try:
        result = subprocess.run(
            [
                "docker", "compose",
                "-f", str(_INFRA_DIR / "docker-compose.yaml"),
                "--profile", "langfuse",
                "up", "-d",
            ],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "MSYS_NO_PATHCONV": "1"},
        )
        if result.returncode == 0:
            log.info("Langfuse started")
        else:
            raise RuntimeError(f"Langfuse failed to start: {result.stderr[:300]}")
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(
            f"Could not start Langfuse: {e}. "
            "Ensure Docker is installed and the Langfuse compose file exists."
        ) from e


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown lifecycle for the Management Console."""
    # ── Startup ──────────────────────────────────────────────────────────
    logger.info("DESMET Management Console starting up")

    # Check Docker availability
    docker_available = shutil.which("docker") is not None
    if not docker_available:
        raise RuntimeError(
            "Docker not found on PATH. Docker is required for Langfuse "
            "(core tracing dependency) and visual platforms."
        )

    # Start Langfuse — core dependency, must succeed
    _start_langfuse(logger)

    statuses = get_platform_statuses()
    running = [s for s in statuses if s.status == "running"]
    if running:
        logger.info(
            "Docker services already running: %s",
            ", ".join(s.name for s in running),
        )
    else:
        logger.info(
            "Docker is available. Start infrastructure from the Management Console when needed."
        )

    # Check API key configuration
    cfg = get_config_status()
    if cfg.api_keys_set:
        logger.info("API keys configured: %s", ", ".join(cfg.api_keys_set))
    else:
        logger.warning("No API keys detected — set them in .env")

    logger.info("Ready — open the Management Console in your browser")

    yield

    # ── Shutdown ─────────────────────────────────────────────────────────
    logger.info("DESMET Management Console shutting down — cleaning up Docker resources")
    cleanup_all_docker()
    logger.info("Shutdown complete")


app = FastAPI(
    title="DESMET Management Console",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── In-memory state for active runs ─────────────────────────────────────


class RunState:
    """Tracks a single benchmark run."""

    def __init__(self, run_id: str, config: dict):
        self.run_id = run_id
        self.config = config
        self.status = "pending"  # pending | running | completed | failed
        self.started_at: datetime | None = None
        self.finished_at: datetime | None = None
        self.logs: list[str] = []
        self.summary: dict[str, Any] | None = None
        self.error: str | None = None


_runs: dict[str, RunState] = {}
_ws_clients: dict[str, list[WebSocket]] = {}  # run_id -> connected clients
_running_tasks: dict[str, asyncio.Task] = {}  # run_id -> background task (for cancellation)


# ── Pydantic models ─────────────────────────────────────────────────────


class RunRequest(BaseModel):
    platforms: list[str]
    stories: list[str] = []
    difficulties: list[str] = []
    stages: list[str] = []
    dry_run: bool = False
    model: str | None = None
    results_dir: str | None = None
    repeats: int = 1
    deploy_mode: str = "remote"


class DockerAction(BaseModel):
    target: str  # flowise, langflow, dify, n8n, langfuse, all


class ScoreSubmission(BaseModel):
    platform_id: str
    story_id: str
    scores: dict[str, float]
    notes: dict[str, str]
    repeat_index: int | None = None

    @field_validator("scores")
    @classmethod
    def scores_in_range(cls, v: dict[str, float]) -> dict[str, float]:
        for dim, score in v.items():
            if not (0 <= score <= 3):
                raise ValueError(f"Score for '{dim}' must be between 0 and 3, got {score}")
        return v


# ── Platform endpoints ──────────────────────────────────────────────────


@app.get("/api/platforms")
async def get_platforms():
    """Return all platforms with registry data and live container status."""
    implemented = set(list_available_platforms())

    platforms = []
    for pid in PLATFORM_PACKAGES:
        name = PLATFORM_NAMES[pid]
        package = PLATFORM_PACKAGES[pid]

        if package is not None:
            from desmet.harness.container_runner import has_image
            if has_image(pid):
                status = "ready"
                infra_type = "Docker (isolated)"
            else:
                installed = is_package_importable(package)
                status = "ready" if installed else "not built"
                infra_type = "Docker (isolated)" if not installed else "Python SDK"
        else:
            container = PLATFORM_CONTAINERS.get(pid)
            if container:
                cstatus = get_container_status(container)
                status = "ready" if cstatus == "running" else cstatus
            else:
                status = "unknown"
            infra_type = "Docker"

        platforms.append(
            {
                "id": pid,
                "name": name,
                "infra_type": infra_type,
                "status": status,
                "implemented": pid in implemented,
                "category": _get_platform_category(pid),
            }
        )

    return {"platforms": platforms}


@app.get("/api/platforms/status")
def get_platform_statuses_endpoint():
    """Return live container status for docker-based platforms (slow — docker inspect)."""
    return {"statuses": get_docker_platform_statuses()}


@app.get("/api/platforms/dev-metrics")
async def get_dev_metrics():
    """Return static developer experience metrics for all platforms."""
    from desmet.harness.dev_metrics import compute_all_dev_metrics, get_shared_loc

    all_metrics = compute_all_dev_metrics()
    return {
        "platforms": {pid: dm.to_dict() for pid, dm in all_metrics.items()},
        "shared_adapter_loc": get_shared_loc(),
    }


@app.get("/api/config")
async def get_config():
    """Return current configuration (model, API keys, Langfuse)."""
    cfg = get_config_status()
    llm = get_llm_config()

    from desmet.webui.model_discovery import get_available_models

    return {
        "model": cfg.model,
        "provider": llm.provider.value,
        "api_keys_set": cfg.api_keys_set,
        "langfuse_status": cfg.langfuse_status,
        "deploy_status": cfg.deploy_status,
        "temperature": llm.temperature,
        "available_models": get_available_models(),
        "valid_stages": ["requirements", "codegen", "testing", "deploy", "all"],
        "difficulty_levels": ["basic", "intermediate", "advanced"],
        "langsmith_available": None,
    }


# ── Docker control ──────────────────────────────────────────────────────


@app.post("/api/docker/up")
def docker_up(action: DockerAction):
    try:
        result = compose_up(action.target)
        if result.returncode == 0:
            return {"success": True, "message": f"Started {action.target}"}
        return {"success": False, "message": result.stderr or "Failed to start"}
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    except FileNotFoundError:
        return {"success": False, "message": "Docker not found"}


@app.post("/api/docker/down")
def docker_down(action: DockerAction):
    try:
        result = compose_down(action.target)
        if result.returncode == 0:
            return {"success": True, "message": f"Stopped {action.target}"}
        return {"success": False, "message": result.stderr or "Failed to stop"}
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    except FileNotFoundError:
        return {"success": False, "message": "Docker not found"}


# ── Infrastructure status ───────────────────────────────────────────────


@app.get("/api/infrastructure")
def get_infrastructure():
    """Return status of infrastructure services (Langfuse, Postgres+Redis)."""
    return {"services": get_infra_statuses()}


# ── Image build endpoints ────────────────────────────────────────────────


@app.post("/api/images/build")
async def build_platform_images(
    request: dict = Body(default={}),
):
    """Build Docker images for SDK platform adapters."""
    from desmet.harness.container_runner import (
        PLATFORM_EXTRA_MAP,
        build_image,
        has_image,
    )

    platforms = request.get("platforms", list(PLATFORM_EXTRA_MAP.keys()))
    results = {}

    def _build_all():
        for pid in platforms:
            if pid not in PLATFORM_EXTRA_MAP:
                results[pid] = {"status": "skipped", "reason": "not an SDK platform"}
                continue
            if has_image(pid):
                results[pid] = {"status": "exists"}
                continue

            log_lines: list[str] = []
            success = build_image(pid, progress_callback=log_lines.append)
            if success:
                results[pid] = {"status": "built"}
            else:
                results[pid] = {"status": "failed", "reason": log_lines[-1] if log_lines else "unknown error"}

    await asyncio.get_running_loop().run_in_executor(None, _build_all)
    return {"images": results}


@app.get("/api/images/status")
def image_status():
    """Return Docker image availability for all SDK platforms."""
    from desmet.harness.container_runner import PLATFORM_EXTRA_MAP, has_image

    return {
        pid: {"exists": has_image(pid)}
        for pid in PLATFORM_EXTRA_MAP
    }


@app.get("/api/images/detail")
def image_details():
    """Return image metadata for all SDK platforms."""
    from desmet.harness.container_runner import PLATFORM_EXTRA_MAP, get_image_details

    result = {}
    for pid in PLATFORM_EXTRA_MAP:
        details = get_image_details(pid)
        if details:
            result[pid] = details
        else:
            result[pid] = {"exists": False, "tag": None, "size_bytes": 0, "created_at": ""}
    return result


@app.delete("/api/images/{platform_id}")
async def delete_platform_image(platform_id: str):
    """Delete a platform's Docker image."""
    from desmet.harness.container_runner import PLATFORM_EXTRA_MAP, delete_image

    if platform_id not in PLATFORM_EXTRA_MAP:
        raise HTTPException(status_code=404, detail="Not an SDK platform")
    success = delete_image(platform_id)
    return {"success": success, "message": "Deleted" if success else "Failed to delete image"}


@app.post("/api/images/{platform_id}/rebuild")
async def rebuild_platform_image(platform_id: str):
    """Delete and rebuild a platform's Docker image."""
    from desmet.harness.container_runner import (
        PLATFORM_EXTRA_MAP,
        build_image,
        delete_image,
    )

    if platform_id not in PLATFORM_EXTRA_MAP:
        raise HTTPException(status_code=404, detail="Not an SDK platform")

    delete_image(platform_id)

    log_lines: list[str] = []
    success = await asyncio.get_running_loop().run_in_executor(
        None, lambda: build_image(platform_id, progress_callback=log_lines.append),
    )
    if success:
        return {"status": "built"}
    return {"status": "failed", "reason": log_lines[-1] if log_lines else "unknown error"}


# ── Story endpoints ─────────────────────────────────────────────────────


@app.get("/api/stories")
async def get_stories(difficulty: str | None = None):
    try:
        stories = load_all_stories(difficulty=difficulty)
    except StoryLoadError as exc:
        return {"stories": [], "error": str(exc)}

    return {
        "stories": [
            {
                "id": s.id,
                "title": s.title,
                "description": s.description,
                "difficulty": s.difficulty.value,
                "category": s.category,
                "acceptance_criteria_count": len(s.acceptance_criteria),
                "time_budget_seconds": s.time_budget_seconds,
                "max_iterations": s.max_iterations,
                "tags": s.tags,
            }
            for s in stories
        ]
    }


# ── Run management ──────────────────────────────────────────────────────


@app.get("/api/runs")
async def list_runs():
    return {
        "runs": [
            {
                "run_id": r.run_id,
                "status": r.status,
                "config": r.config,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "log_count": len(r.logs),
                "error": r.error,
                "summary": r.summary,
            }
            for r in _runs.values()
        ]
    }


@app.post("/api/runs/start")
async def start_run(req: RunRequest):
    # Reject if a run is already active — prevents concurrent API quota exhaustion
    active = next((r for r in _runs.values() if r.status in ("pending", "running")), None)
    if active:
        return {
            "error": f"Run {active.run_id} is already in progress. Cancel it first.",
            "active_run_id": active.run_id,
        }

    run_id = str(uuid.uuid4())[:8]
    run = RunState(run_id=run_id, config=req.model_dump())
    _runs[run_id] = run
    _ws_clients[run_id] = []
    task = asyncio.create_task(_execute_run(run, req))
    _running_tasks[run_id] = task
    return {"run_id": run_id, "status": "started"}


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    run = _runs.get(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {
        "run_id": run.run_id,
        "status": run.status,
        "config": run.config,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "logs": run.logs[-200:],
        "error": run.error,
        "summary": run.summary,
    }


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    run = _runs.get(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.status in ("pending", "running"):
        task = _running_tasks.get(run_id)
        if task and not task.done():
            task.cancel()
        else:
            # Task already done or not tracked — just update state
            run.status = "cancelled"
            run.finished_at = datetime.now(timezone.utc)
            await _broadcast_log(run_id, "[CANCELLED] Run cancelled by user")
    return {"status": run.status}


# ── WebSocket for live logs ─────────────────────────────────────────────


@app.websocket("/ws/images/build")
async def ws_image_build(websocket: WebSocket):
    """Stream Docker image build output over WebSocket.

    Client sends: {"platforms": ["langgraph"]} or {} for all.
    Server streams: {"platform": "...", "phase": "...", "line": "..."}
    Ends with:      {"done": true, "summary": {...}}
    """
    await websocket.accept()
    try:
        raw = await websocket.receive_text()
        request = json.loads(raw) if raw else {}
    except (WebSocketDisconnect, json.JSONDecodeError):
        return

    from desmet.harness.container_runner import (
        PLATFORM_EXTRA_MAP,
        build_image_streaming,
        has_image,
    )

    platforms = request.get("platforms", list(PLATFORM_EXTRA_MAP.keys()))
    summary: dict[str, int] = {"built": 0, "exists": 0, "failed": 0}

    for pid in platforms:
        if pid not in PLATFORM_EXTRA_MAP:
            continue
        if has_image(pid):
            summary["exists"] += 1
            await websocket.send_json({"platform": pid, "status": "exists"})
            continue

        # Run the blocking generator in a thread, forwarding lines
        q: queue.Queue[dict | None] = queue.Queue()

        def _run_build():
            gen = build_image_streaming(pid)
            for msg in gen:
                q.put(msg)
            q.put(None)  # sentinel

        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, _run_build)

        # Drain queue and forward to WebSocket
        build_success = False
        while True:
            try:
                msg = await asyncio.to_thread(q.get, timeout=0.5)
            except Exception:
                if fut.done():
                    break
                continue
            if msg is None:
                break
            await websocket.send_json(msg)
            if msg.get("status") == "built":
                build_success = True
            elif msg.get("status") == "failed":
                build_success = False

        await fut
        summary["built" if build_success else "failed"] += 1

    await websocket.send_json({"done": True, "summary": summary})
    await websocket.close()


@app.websocket("/ws/runs/{run_id}")
async def ws_run_logs(websocket: WebSocket, run_id: str):
    await websocket.accept()
    if run_id not in _ws_clients:
        _ws_clients[run_id] = []
    _ws_clients[run_id].append(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        clients = _ws_clients.get(run_id, [])
        if websocket in clients:
            clients.remove(websocket)


async def _broadcast_log(run_id: str, message: str):
    run = _runs.get(run_id)
    if run:
        run.logs.append(message)
    clients = _ws_clients.get(run_id, [])
    stale: list[WebSocket] = []
    for ws in clients:
        try:
            await ws.send_text(message)
        except Exception:
            stale.append(ws)
    for ws in stale:
        try:
            clients.remove(ws)
        except ValueError:
            pass


# ── Run execution ───────────────────────────────────────────────────────


async def _execute_run(run: RunState, req: RunRequest):
    run.status = "running"
    run.started_at = datetime.now(timezone.utc)

    # Initialize Langfuse tracing for this run (core dependency — will raise
    # RuntimeError if not configured)
    from desmet.observability import init_langfuse, start_session

    init_langfuse()
    start_session(label=run.run_id)


    await _broadcast_log(run.run_id, f"[START] Benchmark run {run.run_id} starting...")
    await _broadcast_log(run.run_id, f"  Platforms: {', '.join(req.platforms)}")
    await _broadcast_log(run.run_id, f"  Stages: {', '.join(req.stages) or 'all'}")
    if req.stories:
        await _broadcast_log(run.run_id, f"  Stories: {', '.join(req.stories)}")
    if req.difficulties:
        await _broadcast_log(run.run_id, f"  Difficulties: {', '.join(req.difficulties)}")
    if req.dry_run:
        await _broadcast_log(run.run_id, "  [DRY RUN]")
    if req.repeats > 1:
        await _broadcast_log(run.run_id, f"  Repeats: {req.repeats}")

    _prev_model = os.environ.get("DESMET_MODEL")
    try:
        if req.model:
            os.environ["DESMET_MODEL"] = req.model
            await _broadcast_log(run.run_id, f"  Model: {req.model}")

        # Load stories, filtering by first selected difficulty (loader takes one)
        first_difficulty = req.difficulties[0] if len(req.difficulties) == 1 else None
        await _broadcast_log(run.run_id, "[LOAD] Loading stories...")
        stories = load_all_stories(difficulty=first_difficulty)

        # Filter by multiple difficulties if more than one selected
        if len(req.difficulties) > 1:
            diff_set = set(req.difficulties)
            stories = [s for s in stories if s.difficulty.value in diff_set]

        # Filter to specific stories if selected
        if req.stories:
            story_set = set(req.stories)
            stories = [s for s in stories if s.id in story_set]

        await _broadcast_log(run.run_id, f"  Found {len(stories)} stories")

        if not stories:
            raise ValueError("No stories found matching the selected filters")

        baseline = resolve_baseline_dir()
        await _broadcast_log(run.run_id, f"  Baseline: {baseline}")

        await _broadcast_log(run.run_id, "[INIT] Resolving platform adapters...")
        adapters = {}
        for pid in req.platforms:
            from desmet.harness.adapter import ContainerOnlyAdapter
            from desmet.harness.container_runner import PLATFORM_EXTRA_MAP, has_image, image_name
            if pid in PLATFORM_EXTRA_MAP:
                # Code frameworks always run in their platform container:
                # in-process they would execute LLM-generated shell
                # commands on the host, and their results would not be
                # comparable.  The runner (re)builds the image and fails
                # this platform's stories if the build fails.
                adapters[pid] = ContainerOnlyAdapter(pid)
                state = "" if has_image(pid) else ", not built yet — building"
                await _broadcast_log(
                    run.run_id, f"  {pid}: container (image {image_name(pid)}{state})"
                )
            else:
                # Visual platforms drive their external service from the host.
                try:
                    adapters[pid] = get_adapter(pid)
                    await _broadcast_log(run.run_id, f"  {pid}: ready")
                except (KeyError, AdapterNotImplementedError, ImportError, ModuleNotFoundError):
                    await _broadcast_log(run.run_id, f"  {pid}: FAILED — adapter not available")

        if not adapters:
            raise ValueError("No valid platform adapters found")

        # Stage filtering: empty list or ["all"] = run everything
        resolved_stage = None
        if req.stages and req.stages != ["all"]:
            resolved_stage = req.stages[0] if len(req.stages) == 1 else None
        config = RunnerConfig(dry_run=req.dry_run, verbose=True, stage=resolved_stage)
        config.repeats = req.repeats
        config.deploy_mode = req.deploy_mode
        for pid, a in adapters.items():
            config.platform_execution_modes[pid] = (
                "container" if isinstance(a, ContainerOnlyAdapter) else "in_process"
            )
        if req.results_dir:
            config.results_dir = Path(req.results_dir)
            config.logs_dir = Path(req.results_dir) / "logs"
        if req.difficulties:
            config.difficulty_levels = [DifficultyLevel(d) for d in req.difficulties]

        # Sync→async bridge: adapters call this from any thread (incl.
        # CrewAI's background thread) and it schedules the broadcast on
        # the event loop.
        _loop = asyncio.get_running_loop()

        def _progress(msg: str) -> None:
            asyncio.run_coroutine_threadsafe(
                _broadcast_log(run.run_id, msg),
                _loop,
            )

        runner = EvaluationRunner(
            config=config,
            platforms=adapters,
            stories=stories,
            baseline_repo=baseline,
            progress_callback=_progress,
        )

        await _broadcast_log(run.run_id, "[RUN] Executing evaluation pipeline...")

        if req.stories and len(req.stories) == 1:
            story_id = req.stories[0]
            # Create a single persistent run BEFORE the per-platform loop
            # so all platform executions share the same DuckDB run_id.
            # Otherwise the Scoring page (which loads "latest run") only
            # sees the last platform that ran.
            shared_run_id = runner.create_run(
                platforms_filter=list(adapters.keys()),
                stories_filter=[story_id],
                platform_ids=list(adapters.keys()),
            )
            try:
                for pid in adapters:
                    await _broadcast_log(run.run_id, f"  Running {story_id} on {pid}...")
                    result = await runner.run_single_story(
                        pid, story_id, run_id=shared_run_id,
                    )
                    await _broadcast_log(
                        run.run_id,
                        f"  {pid}/{story_id}: {result.status.value} ({result.wall_clock_seconds:.1f}s)",
                    )
            finally:
                runner.store.finish_run(shared_run_id)
            run.summary = {"mode": "single_story", "story": story_id, "run_id": shared_run_id}
        else:
            summary = await runner.run_full_evaluation()
            run.summary = summary
            await _broadcast_log(run.run_id, "[RESULTS] Evaluation complete!")
            if summary.get("rankings"):
                for r in summary["rankings"]:
                    await _broadcast_log(
                        run.run_id,
                        f"  #{r['rank']} {r['platform_name']}: "
                        f"score={r['overall_score']:.2f}, "
                        f"completion={r['completion_rate']:.0%}",
                    )

        run.status = "completed"
        await _broadcast_log(run.run_id, f"[DONE] Run {run.run_id} completed successfully")

    except asyncio.CancelledError:
        run.status = "cancelled"
        run.finished_at = datetime.now(timezone.utc)
        await _broadcast_log(run.run_id, "[CANCELLED] Run cancelled by user")
        raise  # must re-raise so asyncio marks the task as cancelled
    except Exception as exc:
        run.status = "failed"
        run.error = str(exc)
        await _broadcast_log(run.run_id, f"[ERROR] {exc}")
    finally:
        run.finished_at = datetime.now(timezone.utc)
        _running_tasks.pop(run.run_id, None)
        # Restore previous model env var
        if _prev_model is not None:
            os.environ["DESMET_MODEL"] = _prev_model
        elif "DESMET_MODEL" in os.environ and req.model:
            del os.environ["DESMET_MODEL"]


# ═══════════════════════════════════════════════════════════════════════════
# Dashboard API endpoints — REST + ECharts JSON
# ═══════════════════════════════════════════════════════════════════════════


@app.get("/api/result-runs")
async def list_result_runs():
    """List all persisted evaluation runs for the run selector."""
    store = _get_result_store()
    df = store.list_runs()
    if df.empty:
        return {"runs": []}
    runs = []
    for _, row in df.iterrows():
        pf = row["platforms_filter"]
        runs.append({
            "run_id": row["run_id"],
            "started_at": str(row["started_at"]) if row["started_at"] else None,
            "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
            "model": row["model"],
            "platforms_filter": list(pf) if isinstance(pf, (list, tuple)) else None,
            "note": row["note"],
        })
    return {"runs": runs}


@app.post("/api/result-runs/{run_id}/export")
async def export_result_run(run_id: str, fmt: str = "json"):
    """Export a run to JSON or CSV."""
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9_\-]+", run_id):
        raise HTTPException(status_code=400, detail="Invalid run_id")
    store = _get_result_store()
    from desmet.dashboard.data import RESULTS_DIR
    if fmt == "csv":
        path = store.export_run_csv(run_id, RESULTS_DIR / f"export_{run_id}.csv")
    else:
        path = store.export_run_json(run_id, RESULTS_DIR / f"export_{run_id}.json")
    return FileResponse(path, filename=path.name)


@app.get("/api/dashboard/stats")
async def dashboard_stats(run_id: str | None = None):
    """High-level stats from persisted results on disk."""
    data = load_results_raw(run_id)
    pdata = data.get("platforms", {})

    platforms_evaluated = list(pdata.keys())
    total_story_runs = 0
    stories_completed = 0
    stories_failed = 0
    unique_stories: set[str] = set()

    for pid, info in pdata.items():
        for sm in info.get("story_metrics", []):
            total_story_runs += 1
            sid = sm.get("story_id", "")
            unique_stories.add(sid)
            if sm.get("success"):
                stories_completed += 1
            else:
                stories_failed += 1

    return {
        "has_data": bool(pdata),
        "platforms_evaluated": platforms_evaluated,
        "platforms_count": len(platforms_evaluated),
        "total_story_runs": total_story_runs,
        "stories_completed": stories_completed,
        "stories_failed": stories_failed,
        "unique_stories": len(unique_stories),
    }


@app.get("/api/dashboard/overview")
async def dashboard_overview(run_id: str | None = None):
    """Overview page data: summary table, scoring progress, colours."""
    import pandas as pd

    data = load_results_raw(run_id)
    platform_ids = get_platform_ids(data)

    if not platform_ids:
        return {"has_data": False}

    summary_df = get_platform_summary_df(data)
    progress = get_scoring_progress(data)
    colours = get_platform_colours(platform_ids)
    dim_avgs = get_rubric_dim_averages(data)

    summary_rows = []
    for _, row in summary_df.iterrows():
        pid = row["platform_id"]
        scored, total = progress.get(pid, (0, 0))
        summary_rows.append(
            {
                "platform_id": pid,
                "platform_name": row["platform_name"],
                "category": row["category"],
                # None until a story is scored; never ranked as 0.
                "overall_score": (
                    round(float(row["overall_score"]), 2)
                    if row["overall_score"] is not None and not pd.isna(row["overall_score"])
                    else None
                ),
                "stories_total": int(row["stories_total"]),
                "stories_completed": int(row["stories_completed"]),
                "completion_rate": round(row["completion_rate"], 3),
                "scored": scored,
                "total_to_score": total,
                "colour": colours.get(pid, "#666"),
                "dim_scores": dim_avgs.get(pid, {}),
            }
        )

    # Sort by score desc, unscored platforms last
    summary_rows.sort(key=lambda r: (r["overall_score"] is not None, r["overall_score"] or 0), reverse=True)

    return {"has_data": True, "platforms": summary_rows, "category_colours": CATEGORY_COLOURS}


@app.get("/api/dashboard/charts/rankings")
async def chart_rankings(run_id: str | None = None):
    """ECharts option for platform rankings bar chart."""
    data = load_results_raw(run_id)
    if not get_platform_ids(data):
        return {"chart": None}
    df = get_platform_summary_df(data)
    return {"chart": bar_platform_rankings(df)}


@app.get("/api/dashboard/charts/completion")
async def chart_completion(run_id: str | None = None):
    """ECharts option for completion rates bar chart."""
    data = load_results_raw(run_id)
    if not get_platform_ids(data):
        return {"chart": None}
    df = get_platform_summary_df(data)
    return {"chart": bar_completion_rates(df)}


@app.get("/api/dashboard/charts/radar")
async def chart_radar(run_id: str | None = None):
    """ECharts option for DESMET dimension radar."""
    data = load_results_raw(run_id)
    pids = get_platform_ids(data)
    if not pids:
        return {"chart": None}

    dim_df = get_dimension_scores_df(data)
    if dim_df.empty:
        return {"chart": None}

    # Build {platform_id: {dim: score}} dict
    dim_scores: dict[str, dict[str, float]] = {}
    for pid in pids:
        pdf = dim_df[dim_df["platform_id"] == pid]
        dim_scores[pid] = {row["dimension"]: row["score"] for _, row in pdf.iterrows()}

    return {"chart": radar_dimensions(dim_scores)}


def _known_mean(df, col: str) -> float | None:
    """Mean of *col*'s known values, rounded; None when the column is absent or
    every value is unknown (e.g. iterations of timed-out stages) — NaN would
    make the JSON response fail.
    """
    import pandas as pd

    if col not in df.columns:
        return None
    vals = pd.to_numeric(df[col], errors="coerce").dropna()
    return round(float(vals.mean()), 1) if not vals.empty else None


@app.get("/api/dashboard/charts/efficiency")
async def chart_efficiency(run_id: str | None = None):
    """ECharts option for efficiency breakdown."""
    data = load_results_raw(run_id)
    if not get_platform_ids(data):
        return {"chart": None}
    metrics_df = get_story_metrics_df(data)
    if metrics_df.empty:
        return {"chart": None}
    return {"chart": bar_efficiency_breakdown(metrics_df)}


@app.get("/api/dashboard/charts/story-comparison")
async def chart_story_comparison(metric: str = "wall_clock_seconds", platforms: str = "", run_id: str | None = None):
    """ECharts option for story-level metric comparison."""
    data = load_results_raw(run_id)
    if not get_platform_ids(data):
        return {"chart": None}
    metrics_df = get_story_metrics_df(data)
    if metrics_df.empty or metric not in metrics_df.columns:
        return {"chart": None}

    if platforms:
        pids = [p.strip() for p in platforms.split(",")]
        metrics_df = metrics_df[metrics_df["platform_id"].isin(pids)]

    return {"chart": bar_story_comparison(metrics_df, metric)}


@app.get("/api/dashboard/charts/dimension/{dimension}")
async def chart_dimension(dimension: str, run_id: str | None = None):
    """ECharts option for a single dimension comparison."""
    data = load_results_raw(run_id)
    if not get_platform_ids(data):
        return {"chart": None}
    dim_df = get_dimension_scores_df(data)
    if dim_df.empty:
        return {"chart": None}
    return {"chart": bar_dimension_comparison(dim_df, dimension)}


def _chart_run_ids(run_ids: str, run_id: str | None) -> list[str]:
    """Runs a chart covers: the comma-separated *run_ids*, else *run_id*,
    else the latest run."""
    ids = [r.strip() for r in run_ids.split(",") if r.strip()]
    if ids:
        return ids
    latest = run_id or _get_result_store().latest_run_id()
    return [latest] if latest else []


@app.get("/api/dashboard/charts/spread")
async def chart_spread(
    metric: str = "tokens_total",
    run_ids: str = "",
    run_id: str | None = None,
    story_id: str | None = None,
    log: bool = False,
):
    """Median, range and each repeat of a metric per platform; one series
    per run (labelled by model) when several runs are given."""
    if metric not in SPREAD_METRICS:
        raise HTTPException(status_code=400, detail=f"metric must be one of {sorted(SPREAD_METRICS)}")
    df = get_execution_frame(_chart_run_ids(run_ids, run_id))
    story = pick_story(df, story_id)
    df = df[df["story_id"] == story] if story else df
    if df.empty or df[metric].isna().all():
        return {"chart": None, "story_id": story}
    # Label each run by its model; two runs of one model are told apart.
    models = df.groupby("run_id")["model"].first().fillna("unknown model")
    dup = models.duplicated(keep=False)
    labels = {rid: f"{m} ({rid[:6]})" if dup[rid] else m for rid, m in models.items()}
    df = df.assign(series=df["run_id"].map(labels))
    title = f"{SPREAD_METRICS[metric]} per platform · {story}"
    return {
        "chart": spread_by_platform(df, metric, SPREAD_METRICS[metric], log=log, title=title),
        "story_id": story,
    }


@app.get("/api/dashboard/charts/criteria")
async def chart_criteria(run_id: str | None = None, story_id: str | None = None):
    """Hidden acceptance criteria pass rate per platform over repeats."""
    df = get_execution_frame(_chart_run_ids("", run_id))
    story = pick_story(df, story_id)
    rates = get_criteria_rates(df[df["story_id"] == story] if story else df)
    if not rates:
        return {"chart": None, "story_id": story}
    return {"chart": heatmap_criteria(rates, title=f"Hidden acceptance criteria · {story}"), "story_id": story}


@app.get("/api/dashboard/framework-metrics")
async def dashboard_framework_metrics(run_id: str | None = None):
    """Return aggregated framework metrics per platform.

    Includes six framework-metrics keys plus cost_usd and total_tokens
    averaged across all stories for the platform.
    """
    data = load_results_raw(run_id)
    platforms_out = []
    for pid, pdata in data.get("platforms", {}).items():
        pname = pdata.get("platform_name", pid)
        story_metrics = pdata.get("story_metrics", [])
        all_fm: list[dict] = [
            sm["framework_metrics"] for sm in story_metrics
            if sm.get("framework_metrics")
        ]
        if not all_fm:
            continue

        avg_metrics: dict[str, float | None] = {}
        for key in ("tokens_per_stage", "iteration_ratio",
                     "redundant_tool_call_rate", "tool_failure_rate",
                     "first_action_latency_ms", "framework_overhead_ms"):
            vals = [fm[key] for fm in all_fm if fm.get(key) is not None]
            avg_metrics[key] = round(sum(vals) / len(vals), 2) if vals else None

        # Cost: average of per-story api_cost_usd, skipping stories without it.
        cost_vals = [
            sm["api_cost_usd"] for sm in story_metrics
            if sm.get("api_cost_usd") is not None
        ]
        avg_metrics["cost_usd"] = (
            round(sum(cost_vals) / len(cost_vals), 4) if cost_vals else None
        )

        # Total tokens: average of (tokens_input + tokens_output) per story,
        # skipping stories where both are missing/None.
        token_sums: list[float] = []
        for sm in story_metrics:
            ti = sm.get("tokens_input")
            to = sm.get("tokens_output")
            if ti is None and to is None:
                continue
            token_sums.append(float((ti or 0) + (to or 0)))
        avg_metrics["total_tokens"] = (
            round(sum(token_sums) / len(token_sums), 2) if token_sums else None
        )

        platforms_out.append({
            "platform_id": pid,
            "platform_name": pname,
            "story_count": len(all_fm),
            "metrics": avg_metrics,
        })
    return {"platforms": platforms_out}


# ── Scoring endpoints ───────────────────────────────────────────────────


@app.get("/api/dashboard/scoring/rubric")
async def get_rubric():
    """Return the DESMET scoring rubric and dimension list."""
    return {"dimensions": SCORING_DIMENSIONS, "rubric": SCORING_RUBRIC}


@app.get("/api/dashboard/scoring/{platform_id}/{story_id}")
async def get_story_score(
    platform_id: str,
    story_id: str,
    run_id: str | None = None,
    repeat_index: int | None = None,
):
    """Get current scores and trace info for one repeat of a platform/story pair.

    Metrics and rubric scores come from the execution row for *repeat_index*
    (default 0; legacy rows without one count as 0).
    """
    repeat = repeat_index or 0
    data = load_results_raw(run_id)
    story_metric = _story_metric(data, platform_id, story_id, repeat)

    if not story_metric:
        return {"found": False}

    # Current scores
    scores = {}
    notes = story_metric.get("scoring_notes", {})
    for dim in SCORING_DIMENSIONS:
        scores[dim] = story_metric.get(f"{dim}_score", 0)

    # This execution's own trace file (or a flagged fallback for old rows)
    loaded, trace_matched = _load_run_trace(story_metric, platform_id, story_id, repeat)
    trace_data = None
    raw_trace: dict = loaded or {}
    if loaded is not None:
        # Flatten stage messages into a top-level messages list
        messages: list[dict] = []
        for stage in (raw_trace.get("stages") or {}).values():
            messages.extend(stage.get("messages", []))
        if messages:
            trace_data = {"messages": messages}
        elif raw_trace.get("messages"):
            trace_data = raw_trace

    # The row's own Langfuse id wins; the file's is only a fallback.
    langfuse_tid = story_metric.get("langfuse_trace_id") or raw_trace.get("langfuse_trace_id")

    # Extract langsmith_run_id from stage data (LangGraph only)
    langsmith_run_id = (
        next(
            (
                s.get("langsmith_run_id")
                for s in (raw_trace.get("stages") or {}).values()
                if s.get("langsmith_run_id")
            ),
            None,
        )
        if loaded is not None
        else None
    )

    return {
        "found": True,
        "repeat_indices": _story_repeat_indices(run_id, platform_id, story_id),
        "scored": is_story_scored(story_metric),
        "scores": scores,
        "notes": notes,
        "wall_clock_seconds": story_metric.get("wall_clock_seconds", 0),
        "iterations": story_metric.get("iterations", 0),
        "tool_calls": story_metric.get("tool_calls", 0),
        "success": story_metric.get("success", False),
        "trace": _sanitize_trace(trace_data) if trace_data else None,
        "langfuse_trace_id": langfuse_tid,
        # False when the local trace shown is the pair's newest file and
        # cannot be tied to this execution (it may be another run's).
        "trace_matched": trace_matched,
        "langsmith_run_id": langsmith_run_id,
        "framework_metrics": story_metric.get("framework_metrics") or None,
    }


@app.get("/api/dashboard/graph/{platform_id}/{story_id}")
async def get_agent_graph(
    platform_id: str, story_id: str, run_id: str | None = None, repeat_index: int = 0
):
    """Build and return the agent communication graph and timeline for a run."""
    sm = _story_metric(load_results_raw(run_id), platform_id, story_id, repeat_index)
    raw_trace, _ = _load_run_trace(sm, platform_id, story_id, repeat_index)
    if raw_trace is None:
        raise HTTPException(status_code=404, detail="No trace files found")
    graph = build_graph(raw_trace)
    timeline = build_timeline(raw_trace)
    result = graph.to_dict()
    result["timeline"] = [e.to_dict() for e in timeline]
    return result


@app.get("/api/dashboard/execution/{platform_id}/{story_id}")
async def get_execution_model(
    platform_id: str,
    story_id: str,
    source: str = "auto",
    run_id: str | None = None,
    repeat_index: int = 0,
):
    """Return the canonical execution model (stages → agent turns → steps).

    ``source`` is ``auto`` (Langfuse when the run has a trace id and the
    server answers, otherwise the local stage file), ``langfuse`` or
    ``local``. Whatever the source, stage success flags come from the local
    file because Langfuse spans do not carry them; nor do they carry a
    usable cost, so the harness-reported stage cost is overlaid too.

    The execution is the run's row for *repeat_index*: its own Langfuse
    trace and its own stage file. A stage file that cannot be tied to the
    row (older rows recorded none) is used only with a note saying so, and
    never overlaid onto that row's Langfuse trace.
    """
    sm = _story_metric(load_results_raw(run_id), platform_id, story_id, repeat_index)
    stage_file, matched = _load_run_trace(sm, platform_id, story_id, repeat_index)
    trace_id = (sm or {}).get("langfuse_trace_id") or (stage_file or {}).get("langfuse_trace_id")
    if stage_file is None and not trace_id:
        raise HTTPException(status_code=404, detail="No trace files found")

    local_model = None
    if stage_file is not None:
        local_model = build_from_stage_file(stage_file)
        local_model.platform_id = local_model.platform_id or platform_id
        local_model.story_id = local_model.story_id or story_id
        if not matched:
            local_model.notes.append(
                "This run's own trace file is not on disk; using the newest file for this "
                "platform and story, which may come from another run."
            )

    model = None
    if source in ("auto", "langfuse") and trace_id:
        detail = await langfuse_fetch_trace(trace_id)
        if detail is not None:
            model = build_from_langfuse(detail, platform_id=platform_id, story_id=story_id)
            if local_model is not None and matched:
                local_by_key = {s.key: s for s in local_model.stages}
                for stage in model.stages:
                    local_stage = local_by_key.get(stage.key)
                    if local_stage is not None:
                        stage.success = local_stage.success
                        stage.error = stage.error or local_stage.error
                        stage.reported_cost_usd = local_stage.reported_cost_usd
            else:
                model.notes.append(
                    "No local trace file for this run: stage pass/fail and cost are unavailable."
                )
        elif source == "langfuse":
            raise HTTPException(status_code=404, detail="Langfuse trace unavailable")
        elif local_model is not None:
            local_model.notes.append("Langfuse trace unavailable; built from the local stage file.")
        else:
            raise HTTPException(status_code=404, detail="Langfuse trace unavailable and no local trace file")
    elif source == "langfuse":
        raise HTTPException(status_code=404, detail="Run has no Langfuse trace id")

    if model is None:
        if local_model is None:
            raise HTTPException(status_code=404, detail="Run has no local trace file")
        model = local_model
    payload = model.to_dict()
    payload["langfuse_trace_id"] = trace_id
    payload["trace_matched"] = matched
    return payload


def _story_budgets() -> dict[str, float]:
    """Map ``story_id`` to ``time_budget_seconds`` for every discoverable story.

    Used by the Likert recompute path so efficiency's time component
    is normalised the same way it was during the run.
    """
    try:
        return {s.id: float(s.time_budget_seconds) for s in load_all_stories()}
    except StoryLoadError:
        return {}


_REPEAT_TRACE_RE = re.compile(r"_r(\d+)_(?:stages|trace)\.json$")


def _trace_files_for_repeat(files: list[Path], repeat: int) -> list[Path]:
    """Keep the trace files of one repeat (``_r<N>`` suffix; repeat 0 has none)."""
    def file_repeat(f: Path) -> int:
        m = _REPEAT_TRACE_RE.search(f.name)
        return int(m.group(1)) if m else 0

    return [f for f in files if file_repeat(f) == repeat]


def _story_metric(data: dict, platform_id: str, story_id: str, repeat: int) -> dict | None:
    """The run's row for one repeat of a platform/story pair (legacy NULL repeat = 0)."""
    for sm in data.get("platforms", {}).get(platform_id, {}).get("story_metrics", []):
        if sm.get("story_id") == story_id and (sm.get("repeat_index") or 0) == repeat:
            return sm
    return None


def _load_run_trace(
    story_metric: dict | None, platform_id: str, story_id: str, repeat: int
) -> tuple[dict | None, bool]:
    """Load the trace file of this execution; ``(trace, matched)``.

    Prefers the file the execution row recorded. Older rows did not record
    one, so the pair's newest file for the repeat is used instead, and it
    only counts as matched when its Langfuse trace id is the row's own.
    Otherwise it may come from any run, and callers must say so.
    """
    if story_metric is not None:
        own = own_trace_file(story_metric, platform_id, story_id)
        if own is not None:
            return load_trace(own), True
    files = _trace_files_for_repeat(list_trace_files(platform_id, story_id), repeat)
    if not files:
        return None, False
    raw = load_trace(files[-1])
    row_tid = (story_metric or {}).get("langfuse_trace_id")
    return raw, bool(row_tid) and raw.get("langfuse_trace_id") == row_tid


def _story_repeat_indices(run_id: str | None, platform_id: str, story_id: str) -> list[int]:
    store = _get_result_store()
    target_run = run_id or store.latest_run_id()
    return store.repeat_indices(target_run, platform_id, story_id) if target_run else []


@app.post("/api/dashboard/scoring/submit")
async def submit_score(submission: ScoreSubmission, run_id: str | None = None):
    """Submit rubric scores for a platform/story pair.

    Writes rubric (0-3) columns to DuckDB, then recomputes the four
    Likert (1-5) dimension scores and ``overall_score`` for the platform
    so downstream exports stay in sync.
    """
    store = _get_result_store()
    target_run = run_id or store.latest_run_id()
    if target_run and submission.repeat_index is None:
        repeats = store.repeat_indices(
            target_run, submission.platform_id, submission.story_id
        )
        if len(repeats) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"repeat_index required: this story has {len(repeats)} repeats",
            )

    data = load_results_raw(run_id)
    update_story_scores(
        data,
        submission.platform_id,
        submission.story_id,
        submission.scores,
        submission.notes,
        submission.repeat_index,
    )
    save_results(data)

    recomputed: dict[str, float] = {}
    if target_run:
        store.update_rubric_scores_by_story(
            target_run,
            submission.platform_id,
            submission.story_id,
            submission.scores,
            repeat_index=submission.repeat_index,
        )
        try:
            recomputed = recompute_platform_likert_from_store(
                store,
                target_run,
                submission.platform_id,
                _story_budgets(),
            )
        except KeyError as e:
            raise HTTPException(
                status_code=409, detail=f"No time budget known for story {e.args[0]}"
            ) from e

    return {"success": True, "likert": recomputed}


@app.post("/api/dashboard/scoring/recompute")
async def recompute_scores(run_id: str | None = None):
    """Rebuild Likert scores for every platform in a run from stored rubric data.

    Useful after importing legacy runs, bulk-editing rubric scores, or
    changing the aggregation formulas in ``calculate_dimension_scores``.
    """
    store = _get_result_store()
    target_run = run_id or store.latest_run_id()
    if not target_run:
        raise HTTPException(status_code=404, detail="No run found")

    budgets = _story_budgets()
    from desmet.harness.metrics import backfill_outcome_rubric
    try:
        backfill_outcome_rubric(store, target_run, budgets)
    except KeyError as e:
        raise HTTPException(
            status_code=409, detail=f"No time budget known for story {e.args[0]}"
        ) from e
    exec_df = store.get_executions(target_run)
    platforms = sorted({str(pid) for pid in exec_df["platform_id"].unique()})

    updated: dict[str, dict[str, float]] = {}
    for pid in platforms:
        try:
            updated[pid] = recompute_platform_likert_from_store(
                store, target_run, pid, budgets
            )
        except KeyError as e:
            raise HTTPException(
                status_code=409, detail=f"No time budget known for story {e.args[0]}"
            ) from e
    return {"run_id": target_run, "platforms": updated}


@app.get("/api/dashboard/scoring/queue")
async def scoring_queue(day: str | None = None):
    """Executions awaiting (or done with) manual review, grouped by model.

    Covers every run started on *day* (``YYYY-MM-DD``, default the latest
    run's day), so a model's re-runs appear together.
    """
    if day is not None:
        import re as _re
        if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    return get_scoring_queue(_get_result_store(), day)


@app.get("/api/dashboard/scoring/progress")
async def scoring_progress(run_id: str | None = None):
    """Return per-platform scoring progress."""
    data = load_results_raw(run_id)
    progress = get_scoring_progress(data)
    return {"progress": {pid: {"scored": s, "total": t} for pid, (s, t) in progress.items()}}


@app.get("/api/dashboard/scoring/availability")
async def scoring_availability(run_id: str | None = None):
    """Which platform/story pairs have results in the run and traces on disk.

    Drives the Scoring page picker: each cell says whether the platform ran
    the story, passed it and has been scored.
    """
    data = load_results_raw(run_id)
    return {"run_id": data.get("run_id"), "platforms": get_story_availability(data, list_traced_pairs())}


@app.get("/api/dashboard/scoring/matrix")
async def scoring_matrix(run_id: str | None = None):
    """Platform × 6-dimension rubric average score matrix.

    Returns all platforms sorted by sum of dimension averages (highest first).
    Platforms with no scored stories have None for all dimensions.
    """
    data = load_results_raw(run_id)
    pids = get_platform_ids(data)
    if not pids:
        return {"platforms": [], "dimensions": SCORING_DIMENSIONS}

    colours = get_platform_colours(pids)
    avgs = get_rubric_dim_averages(data)
    progress = get_scoring_progress(data)

    rows = []
    for pid in pids:
        pdata = data["platforms"][pid]
        scored_count, _ = progress.get(pid, (0, 0))
        rows.append(
            {
                "platform_id": pid,
                "platform_name": pdata.get("platform_name", pid),
                "colour": colours.get(pid, "#666"),
                "scores": avgs.get(pid, {}),
                "scored_count": scored_count,
            }
        )

    # Sort highest total first (None counts as 0)
    rows.sort(
        key=lambda r: sum(v or 0.0 for v in r["scores"].values()),
        reverse=True,
    )
    return {"platforms": rows, "dimensions": SCORING_DIMENSIONS}


# ── Story detail endpoint ───────────────────────────────────────────────


@app.get("/api/dashboard/story/{story_id}")
async def story_detail(story_id: str, run_id: str | None = None):
    """Per-platform, per-repeat performance for one story.

    One row per execution, keyed ``"<platform_id>#<repeat_index>"``; the
    trace and Langfuse id maps use the same key so each repeat opens its
    own trace, not repeat 0's.
    """
    data = load_results_raw(run_id)
    pids = get_platform_ids(data)

    rows = []
    traces = {}
    langfuse_trace_ids = {}
    for pid in pids:
        pdata = data["platforms"][pid]
        pname = pdata.get("platform_name", pid)
        metrics = sorted(
            (sm for sm in pdata.get("story_metrics", []) if sm.get("story_id") == story_id),
            key=lambda sm: sm.get("repeat_index") or 0,
        )
        for sm in metrics:
            repeat = sm.get("repeat_index") or 0
            key = f"{pid}#{repeat}"
            row = {
                "key": key,
                "platform_id": pid,
                "platform_name": pname,
                "repeat_index": repeat,
                "repeat_count": len(metrics),
                "success": sm.get("success", False),
                "completed": sm.get("completed"),
                "tests_run": sm.get("tests_run"),
                "tests_passed": sm.get("tests_passed"),
                "wall_clock_seconds": sm.get("wall_clock_seconds"),
                "iterations": sm.get("iterations"),
                "tool_calls": sm.get("tool_calls"),
                "colour": get_platform_colour(pid),
            }
            for dim in SCORING_DIMENSIONS:
                row[f"{dim}_score"] = sm.get(f"{dim}_score", None)
            rows.append(row)

            trace, _ = _load_run_trace(sm, pid, story_id, repeat)
            if trace is not None:
                traces[key] = _sanitize_trace(_flatten_trace_messages(trace))
            tid = sm.get("langfuse_trace_id") or (trace or {}).get("langfuse_trace_id")
            if tid:
                langfuse_trace_ids[key] = tid

    return {
        "story_id": story_id,
        "platforms": rows,
        "traces": traces,
        "langfuse_trace_ids": langfuse_trace_ids,
    }


def _flatten_trace_messages(raw: dict[str, Any]) -> dict[str, Any]:
    """Stage trace files keep messages per stage; views want one list."""
    if raw.get("messages"):
        return raw
    messages: list[dict] = []
    for stage in (raw.get("stages") or {}).values():
        messages.extend(stage.get("messages", []))
    return {**raw, "messages": messages}


@app.get("/api/dashboard/comparison")
async def comparison_data(platforms: str = "", run_id: str | None = None):
    """Return data needed for the comparison page."""
    data = load_results_raw(run_id)
    pids = get_platform_ids(data)

    if platforms:
        selected = [p.strip() for p in platforms.split(",")]
        pids = [p for p in pids if p in selected]

    if len(pids) < 2:
        return {
            "error": "Select at least 2 platforms",
            "platforms_available": get_platform_ids(data),
        }

    summary_df = get_platform_summary_df(data)
    metrics_df = get_story_metrics_df(data)
    dim_df = get_dimension_scores_df(data)

    # Filter to selected
    summary_df = summary_df[summary_df["platform_id"].isin(pids)]
    metrics_df = (
        metrics_df[metrics_df["platform_id"].isin(pids)] if not metrics_df.empty else metrics_df
    )
    dim_df = dim_df[dim_df["platform_id"].isin(pids)] if not dim_df.empty else dim_df

    # Efficiency averages
    efficiency = {}
    if not metrics_df.empty:
        for pid in pids:
            pdf = metrics_df[metrics_df["platform_id"] == pid]
            efficiency[pid] = {
                "avg_time": _known_mean(pdf, "wall_clock_seconds"),
                "avg_iterations": _known_mean(pdf, "iterations"),
                "avg_tool_calls": _known_mean(pdf, "tool_calls"),
            }

    # Category averages
    cat_avgs: dict[str, dict[str, float]] = {}
    if not dim_df.empty:
        for _, row in dim_df.iterrows():
            cat = _get_platform_category(row["platform_id"])
            dim = row["dimension"]
            key = f"{cat}/{dim}"
            if key not in cat_avgs:
                cat_avgs[key] = {"sum": 0, "count": 0}
            cat_avgs[key]["sum"] += row["score"]
            cat_avgs[key]["count"] += 1

    return {
        "selected_platforms": pids,
        "all_platforms": get_platform_ids(data),
        "colours": get_platform_colours(pids),
        "efficiency": efficiency,
        "dimensions": SCORING_DIMENSIONS,
    }


# ── Helpers ─────────────────────────────────────────────────────────────

_CATEGORY_DISPLAY: dict[str, str] = {
    "multi_agent_framework": "Multi-Agent Framework",
    "agent_sdk_runtime": "Agent SDK Runtime",
    "visual_workflow_platform": "Visual Workflow",
}


def _get_platform_category(platform_id: str) -> str:
    from desmet.adapters.registry import load_platform_info

    try:
        info = load_platform_info(platform_id)
        return _CATEGORY_DISPLAY.get(info.category.value, info.category.value)
    except KeyError:
        return "Unknown"


def _sanitize_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """Trim trace messages to prevent huge payloads."""
    sanitized = dict(trace)
    messages = sanitized.get("messages", [])
    trimmed = []
    for msg in messages[:100]:  # max 100 messages
        m = dict(msg)
        content = m.get("content", "")
        if isinstance(content, str) and len(content) > 800:
            m["content"] = content[:800] + "… [truncated]"
        trimmed.append(m)
    sanitized["messages"] = trimmed
    return sanitized


# ── Langfuse trace proxy ─────────────────────────────────────────────────


@app.get("/api/langfuse/status")
async def langfuse_status():
    return await langfuse_check_status()


@app.get("/api/langsmith/status")
async def langsmith_status():
    """Check LangSmith availability."""
    return await langsmith_check_status()


@app.get("/api/langsmith/runs/{run_id}")
async def langsmith_run(run_id: str):
    """Proxy a LangSmith run tree for the webUI trace viewer."""
    result = await langsmith_fetch_run_tree(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="LangSmith unavailable or run not found")
    return result


@app.get("/api/langfuse/traces")
async def langfuse_traces(
    session_id: str | None = None,
    tag: str | None = None,
    limit: int = 50,
):
    tags = [tag] if tag else None
    traces = await langfuse_fetch_traces(session_id=session_id, tags=tags, limit=limit)
    return {
        "traces": traces,
        "langfuse_available": len(traces) > 0 or (await langfuse_check_status())["available"],
    }


@app.get("/api/langfuse/traces/{trace_id}")
async def langfuse_trace_detail(trace_id: str):
    data = await langfuse_fetch_trace(trace_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Trace not found or Langfuse unavailable")
    return data


# ── Serve Svelte frontend ────────────────────────────────────────────────

FRONTEND_DIR = Path(__file__).parent / "frontend" / "dist"

if (FRONTEND_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIR / "assets"), name="assets")


@app.get("/")
async def serve_frontend():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(index)
    return {"message": "DESMET Management Console API. Frontend not built yet."}


@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    if full_path.startswith("api/") or full_path.startswith("ws/"):
        raise HTTPException(status_code=404, detail="Not found")
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(index)
    return {"message": "DESMET Management Console API"}
