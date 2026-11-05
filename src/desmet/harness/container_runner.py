"""Container runner for per-platform isolated evaluation.

Manages Docker images (build/check) and runs adapter stages inside
per-platform containers.  The host serializes StageContext to JSON,
the container runs the entrypoint, and the result comes back as
StageResult JSON on stdout with progress on stderr.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from desmet.harness.context import StageContext
from desmet.harness.resource_monitor import ResourceMonitor
from desmet.harness.results import StageResult, failed_stage_result
from desmet.platforms_config import get_platform_field, get_platforms_config

_log = logging.getLogger(__name__)

_INFRA_DIR = Path(__file__).resolve().parents[3] / "infrastructure"
_IMAGE_TAG = "1.0"
_BASE_IMAGE = f"desmet-eval-base:{_IMAGE_TAG}"

_STAGE_NAMES = {"requirements", "codegen", "testing", "deploy"}

# Workspace context file written by harness versions before the context
# moved to stdin; removed from reused workspaces so agents cannot read it.
LEGACY_CONTEXT_FILE = ".desmet-context.json"

# Progress lines end with "(<elapsed>s, <cumulative> tokens)"; on timeout
# the last value is the only token count we have for the killed stage.
_PROGRESS_TOKENS_RE = re.compile(r"\(\s*\d+s,\s*([\d,]+) tokens\)")
# Tool progress lines start "tool <n> — <name>"; the highest n seen is a
# lower bound on the killed stage's tool calls.
_PROGRESS_TOOL_RE = re.compile(r"^\s*tool (\d+) [—-] ")
# One line per LLM call abandoned at its total-time deadline
# (adapters/_shared/deadline.py ``_note_hit``); the adapter's own
# ``llm_deadline_hits`` metric is lost with a killed stage, these are not.
_PROGRESS_DEADLINE_RE = re.compile(r"^\s*\[llm\] LLM call exceeded \d+s deadline")

# Built from config/platforms.yaml — maps SDK platform IDs to their pip extra.
# Visual platforms (no pip_extra) are excluded.
PLATFORM_EXTRA_MAP: dict[str, str] = {
    pid: data["pip_extra"] for pid, data in get_platforms_config().items() if data.get("pip_extra")
}


def image_name(platform_id: str) -> str:
    """Return the Docker image tag for a platform."""
    suffix = get_platform_field(platform_id, "pip_extra", platform_id)
    return f"desmet-eval-{suffix}:{_IMAGE_TAG}"


def dockerfile_path(platform_id: str) -> Path:
    """Return the Dockerfile path for a platform.

    Prefers a platform-specific ``Dockerfile.<extra>`` if it exists
    (escape hatch for platforms that need custom system packages,
    a different base image, or compile steps).  Falls back to the
    shared ``Dockerfile.platform`` template, which takes the
    ``PLATFORM_EXTRA`` build-arg to install only that platform's
    uv extra.
    """
    suffix = get_platform_field(platform_id, "pip_extra", platform_id)
    specific = _INFRA_DIR / f"Dockerfile.{suffix}"
    if specific.exists():
        return specific
    return _INFRA_DIR / "Dockerfile.platform"


def _platform_build_args(platform_id: str) -> list[str]:
    """Return ``--build-arg`` flags for a platform image build.

    When using the shared ``Dockerfile.platform`` template, we pass
    ``PLATFORM_EXTRA`` so the template knows which uv extra to install.
    Platform-specific Dockerfiles don't need any build args, but it's
    harmless to pass an unused one.
    """
    suffix = get_platform_field(platform_id, "pip_extra", platform_id)
    return ["--build-arg", f"PLATFORM_EXTRA={suffix}"]


def has_image(platform_id: str) -> bool:
    """Check if the Docker image for a platform exists."""
    tag = image_name(platform_id)
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", tag],
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def image_digest(platform_id: str) -> str | None:
    """Return the image ID (content digest) for a platform, or None on failure."""
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image_name(platform_id)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    out = result.stdout.strip()
    return out if result.returncode == 0 and out else None


def build_image(
    platform_id: str,
    progress_callback: Callable[[str], None] | None = None,
) -> bool:
    """Build the Docker image for a platform.

    Always rebuilds both the base and platform images so that source
    code and config changes are picked up.  The base image is rebuilt
    without cache to ensure ``COPY src/`` and ``COPY config/`` layers
    reflect the current working tree.
    """
    project_root = Path(__file__).resolve().parents[3]

    # Always rebuild base image (src/ and config/ may have changed)
    if progress_callback:
        progress_callback(f"Building base image {_BASE_IMAGE}...")
    try:
        base_result = subprocess.run(
            [
                "docker",
                "build",
                "-f",
                str(_INFRA_DIR / "Dockerfile.base"),
                "-t",
                _BASE_IMAGE,
                str(project_root),
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if base_result.returncode != 0:
            _log.error("Base image build failed: %s", base_result.stderr)
            if progress_callback:
                progress_callback(f"Base image build FAILED: {base_result.stderr[:200]}")
            return False
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False

    # Build platform image (FROM base + uv sync --extra <platform>)
    tag = image_name(platform_id)
    df = dockerfile_path(platform_id)
    build_args = _platform_build_args(platform_id)
    if progress_callback:
        progress_callback(f"Building {tag}...")

    try:
        result = subprocess.run(
            [
                "docker",
                "build",
                "-f",
                str(df),
                *build_args,
                "-t",
                tag,
                str(project_root),
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            _log.error("Image build failed for %s: %s", platform_id, result.stderr)
            if progress_callback:
                progress_callback(f"Build FAILED for {tag}: {result.stderr[:200]}")
            return False
        if progress_callback:
            progress_callback(f"Built {tag}")
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        _log.error("Image build error: %s", e)
        return False


def delete_image(platform_id: str) -> bool:
    """Remove the Docker image for a platform. Returns True on success."""
    tag = image_name(platform_id)
    try:
        result = subprocess.run(
            ["docker", "rmi", tag],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def delete_all_eval_images(
    include_base: bool = True,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, bool]:
    """Remove every ``desmet-eval-*`` platform image and optionally the base.

    Called on shutdown when --clean-on-exit is set so the next run starts
    from a clean slate — avoids the stale Docker layer cache problem
    where an old ``_tools.py`` (or any other source file) sticks around
    inside the base image because its COPY layer was cached.

    Only touches images tagged ``desmet-eval-*:1.0`` — does NOT touch
    visual platform containers (n8n, dify, etc.) or user data volumes.

    Returns a map of tag -> success for each image processed.
    """
    results: dict[str, bool] = {}
    for platform_id in PLATFORM_EXTRA_MAP:
        tag = image_name(platform_id)
        if progress_callback:
            progress_callback(f"Removing {tag}...")
        results[tag] = delete_image(platform_id)

    if include_base:
        if progress_callback:
            progress_callback(f"Removing {_BASE_IMAGE}...")
        try:
            result = subprocess.run(
                ["docker", "rmi", _BASE_IMAGE],
                capture_output=True,
                text=True,
                timeout=30,
            )
            results[_BASE_IMAGE] = result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            results[_BASE_IMAGE] = False

    return results


def get_image_details(platform_id: str) -> dict[str, Any] | None:
    """Return image metadata (size, creation date) or None if not found."""
    tag = image_name(platform_id)
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", tag],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        if not data:
            return None
        return {
            "exists": True,
            "tag": tag,
            "size_bytes": data[0].get("Size", 0),
            "created_at": data[0].get("Created", ""),
        }
    except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def build_image_streaming(
    platform_id: str,
) -> Generator[dict[str, str], None, bool]:
    """Build a platform image, yielding progress dicts line-by-line.

    Yields dicts like:
        {"platform": "langgraph", "phase": "base", "line": "Step 3/8 ..."}
        {"platform": "langgraph", "status": "built"}

    Returns True on success (accessible via generator .value after StopIteration).
    """
    project_root = Path(__file__).resolve().parents[3]

    # Check base image
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", _BASE_IMAGE],
            capture_output=True,
            timeout=10,
        )
        need_base = probe.returncode != 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        yield {"platform": platform_id, "status": "failed", "error": "Docker not available"}
        return False

    if need_base:
        yield {"platform": platform_id, "phase": "base", "line": f"Building {_BASE_IMAGE}..."}
        proc = subprocess.Popen(
            [
                "docker",
                "build",
                "-f",
                str(_INFRA_DIR / "Dockerfile.base"),
                "-t",
                _BASE_IMAGE,
                str(project_root),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for line in proc.stdout:
                yield {"platform": platform_id, "phase": "base", "line": line.rstrip()}
        finally:
            proc.stdout.close()
            proc.wait()
        if proc.returncode != 0:
            yield {"platform": platform_id, "status": "failed", "error": "Base image build failed"}
            return False

    # Build platform image
    tag = image_name(platform_id)
    df = dockerfile_path(platform_id)
    build_args = _platform_build_args(platform_id)
    yield {"platform": platform_id, "phase": "platform", "line": f"Building {tag}..."}

    proc = subprocess.Popen(
        [
            "docker",
            "build",
            "-f",
            str(df),
            *build_args,
            "-t",
            tag,
            str(project_root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for line in proc.stdout:
            yield {"platform": platform_id, "phase": "platform", "line": line.rstrip()}
    finally:
        proc.stdout.close()
        proc.wait()

    if proc.returncode != 0:
        yield {"platform": platform_id, "status": "failed", "error": f"Build failed for {tag}"}
        return False

    yield {"platform": platform_id, "status": "built"}
    return True


def _container_name(platform_id: str, story_id: str) -> str:
    """Deterministic container name for a platform+story run."""
    suffix = get_platform_field(platform_id, "pip_extra", platform_id)
    return f"desmet-run-{suffix}-{story_id}"


def _ensure_container(
    platform_id: str,
    story_id: str,
    workspace: Path,
    deploy_mode: str,
) -> str:
    """Start a persistent container for the platform+story.

    Returns the container name. Reuses existing container if running.
    """
    name = _container_name(platform_id, story_id)

    # Check if already running
    try:
        probe = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if probe.returncode == 0 and "true" in probe.stdout.lower():
            return name
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Remove stale container if exists
    subprocess.run(
        ["docker", "rm", "-f", name],
        capture_output=True,
        timeout=10,
    )

    # Start container
    workspace_abs = str(workspace.resolve()).replace("\\", "/")
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    tag = image_name(platform_id)

    # Pass through API keys and config env vars.
    # The deploy stage's _deploy_remote tool runs INSIDE the container
    # but the host owns the deploy credentials, so DEPLOY_* must be
    # forwarded explicitly (the host .env loads them via load_dotenv()
    # but they don't reach the container otherwise).  DEPLOY_KEY_PATH
    # is handled separately below: the host file is bind-mounted into
    # the container and the env var is rewritten to point at the
    # in-container path.
    _PASSTHROUGH_VARS = [
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGSMITH_API_KEY",
        "LANGCHAIN_API_KEY",
        "DESMET_MODEL",
        "DESMET_TEMPERATURE",
        "DESMET_PROVIDER",
        "DEPLOY_HOST",
        "DEPLOY_PORT",
        "DEPLOY_USER",
        "DEPLOY_REPO",
        "DEPLOY_BASE_PATH",
    ]
    # Deploy mode travels with the stage context, not the process env.
    env_flags: list[str] = ["-e", f"DESMET_DEPLOY_MODE={deploy_mode}"]
    for var in _PASSTHROUGH_VARS:
        val = os.environ.get(var)
        if val:
            # The host .env uses localhost for Langfuse, but inside a
            # container localhost is the container itself.  Rewrite to
            # the Docker service name so traces reach Langfuse.
            if var == "LANGFUSE_HOST" and "localhost" in val:
                val = "http://desmet-langfuse-web:3000"
            env_flags.extend(["-e", f"{var}={val}"])

    # Bind-mount the deploy SSH key (read-only) when remote deploy is
    # configured.  The container's ssh client will refer to the key via
    # /run/secrets/deploy_key, so the env var DEPLOY_KEY_PATH inside
    # the container is set to that fixed path regardless of where the
    # host file lives.
    deploy_key_host = os.environ.get("DEPLOY_KEY_PATH", "")
    deploy_key_mount: list[str] = []
    if deploy_mode != "local" and deploy_key_host:
        expanded = os.path.expanduser(deploy_key_host)
        if os.path.isfile(expanded):
            host_path = str(Path(expanded).resolve()).replace("\\", "/")
            deploy_key_mount = [
                "-v",
                f"{host_path}:/run/secrets/deploy_key:ro",
            ]
            env_flags.extend(["-e", "DEPLOY_KEY_PATH=/run/secrets/deploy_key"])
        else:
            _log.warning(
                "DEPLOY_KEY_PATH=%s does not exist on host; deploy stage "
                "will fall back to DEPLOY_KEY_PATH-required error",
                deploy_key_host,
            )

    # Join desmet-network if it exists (created by docker-compose for
    # Langfuse, Postgres, etc.), otherwise run on the default bridge.
    network_flags: list[str] = []
    try:
        probe = subprocess.run(
            ["docker", "network", "inspect", "desmet-network"],
            capture_output=True,
            timeout=10,
        )
        if probe.returncode == 0:
            network_flags = ["--network", "desmet-network"]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    result = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            *network_flags,
            *env_flags,
            "-v",
            f"{workspace_abs}:/workspace",
            *deploy_key_mount,
            "-w",
            "/workspace",
            tag,
            "bash",
            "-c",
            "sleep infinity",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to start container {name}: {result.stderr}")
    return name


def stop_container(platform_id: str, story_id: str) -> None:
    """Stop and remove the container for a platform+story."""
    name = _container_name(platform_id, story_id)
    try:
        subprocess.run(
            ["docker", "rm", "-f", name],
            capture_output=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def _current_trace_propagation_env() -> list[str]:
    """Build ``-e TRACEPARENT=...`` flags from the current OTel span.

    Called immediately before ``docker exec`` so the container's
    Langfuse SDK can attach to the host's ongoing stage span (rather
    than starting its own root trace).  Returns an empty list when no
    span is active or the OTel SDK is unavailable, so non-traced
    callers (tests, dry runs) keep working.

    The W3C ``traceparent`` format is ``00-<trace_id>-<span_id>-<flags>``.
    """
    try:
        from opentelemetry import trace as otel_trace

        span = otel_trace.get_current_span()
        ctx = span.get_span_context() if span else None
        if not ctx or not ctx.is_valid:
            return []
        traceparent = (
            f"00-{format(ctx.trace_id, '032x')}"
            f"-{format(ctx.span_id, '016x')}"
            f"-{format(ctx.trace_flags, '02x')}"
        )
        flags = ["-e", f"TRACEPARENT={traceparent}"]
        if ctx.trace_state:
            flags.extend(["-e", f"TRACESTATE={ctx.trace_state.to_header()}"])
        return flags
    except Exception:  # pragma: no cover — propagation is best-effort
        return []


def _timed_out_result(
    platform_id: str,
    stage_name: str,
    tokens_seen: int,
    resource_summary: Any | None,
    timeout_seconds: int,
    tool_calls_seen: int = 0,
    deadline_hits_seen: int = 0,
) -> StageResult:
    """Failed StageResult for a stage killed at ``timeout_seconds``.

    The container's own result JSON is lost with the process, so tokens
    come from the last progress line (input/output split unknown, recorded
    as input) and cost is priced at the input rate — both lower bounds, as
    is the tool-call count (highest tool number in the progress stream).
    The progress line carries no call count, so iterations and llm_calls
    are unknown (None, stored as NULL), not 0. LLM calls abandoned at the
    per-call deadline are counted from their progress lines.
    """
    from desmet import llm_config
    from desmet.cost_calculator import estimate_cost

    model = llm_config.get_config().model
    result = failed_stage_result(
        platform_id,
        stage_name,
        f"Stage timed out after {timeout_seconds}s",
        wall_clock_seconds=float(timeout_seconds),
    )
    result.iterations = None
    result.tool_calls_count = tool_calls_seen
    result.tokens_input = tokens_seen
    result.cost_usd = (
        estimate_cost(model, input_tokens=tokens_seen) if model and tokens_seen else 0.0
    )
    result.framework_metrics = {"timed_out": 1.0, "llm_calls": None, "budget_exhausted": 0.0}
    if deadline_hits_seen:
        result.framework_metrics["llm_deadline_hits"] = float(deadline_hits_seen)
    if resource_summary is not None:
        result.resource_metrics = resource_summary.to_dict()
    return result


async def run_stage_in_container(
    platform_id: str,
    stage_name: str,
    context: StageContext,
    progress_callback: Callable[[str], None] | None = None,
    *,
    timeout_seconds: int,
) -> StageResult:
    """Run an adapter stage inside a per-platform Docker container.

    Writes StageContext JSON to the workspace, runs the entrypoint via
    docker exec, streams stderr for progress, and parses stdout as
    StageResult JSON.
    """
    if stage_name not in _STAGE_NAMES:
        raise ValueError(f"Unknown stage: {stage_name}")

    # Ensure image and container
    if not has_image(platform_id):
        build_image(platform_id, progress_callback)

    story_id = context.story.id
    container = _ensure_container(
        platform_id, story_id, context.workspace, context.deploy_mode,
    )

    monitor = ResourceMonitor(container, poll_interval=2.0)
    monitor.start()

    # Context JSON goes to the entrypoint over stdin, never to a file:
    # a .desmet-context.json in /workspace (one line, ~0.5 MB of earlier
    # stage outputs) was found by the agents' search_code / read_file and
    # bloated their prompts by up to ~200k tokens.  The host workspace is
    # mounted at /workspace, so rewrite the path for the adapter tools.
    ctx_data = context.to_dict()
    ctx_data["workspace"] = "/workspace"
    ctx_data.setdefault("metadata", {})["stage_name"] = stage_name
    ctx_bytes = json.dumps(ctx_data).encode("utf-8")
    # Left behind by harness versions that wrote the context file.
    try:
        (context.workspace / LEGACY_CONTEXT_FILE).unlink(missing_ok=True)
    except OSError:
        pass

    # Run entrypoint via docker exec, streaming stderr.
    # Pass the host's current OTel span context as TRACEPARENT so that
    # all spans created inside the container — Langfuse, LangChain
    # callbacks, OpenInference instrumentors — become children of the
    # host's stage span and land in a single Langfuse trace.
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    trace_env_flags = _current_trace_propagation_env()
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "exec",
        "-i",
        *trace_env_flags,
        container,
        "/app/.venv/bin/python",
        "-m",
        "desmet.harness.entrypoint",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    # Stream stderr (progress) line by line
    last_tokens = 0
    last_tool = 0
    deadline_hits = 0

    async def _stream_stderr():
        nonlocal last_tokens, last_tool, deadline_hits
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            m = _PROGRESS_TOKENS_RE.search(text)
            if m:
                last_tokens = max(last_tokens, int(m.group(1).replace(",", "")))
            t = _PROGRESS_TOOL_RE.match(text)
            if t:
                last_tool = max(last_tool, int(t.group(1)))
            if _PROGRESS_DEADLINE_RE.match(text):
                deadline_hits += 1
            if text and progress_callback:
                progress_callback(text)

    async def _collect() -> bytes:
        try:
            proc.stdin.write(ctx_bytes)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            # docker exec died before reading; its stderr/exit code
            # reach the normal failed-result path below.
            pass
        out = await proc.stdout.read()
        await stderr_task
        await proc.wait()
        return out

    stderr_task = asyncio.create_task(_stream_stderr())
    try:
        stdout_data = await asyncio.wait_for(_collect(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        resource_summary = monitor.stop()
        proc.kill()
        await proc.wait()
        stderr_task.cancel()
        # Killing `docker exec` leaves the agent running inside the
        # container; removing the container stops it.
        stop_container(platform_id, story_id)
        if progress_callback:
            progress_callback(
                f"  [{stage_name.upper()}] TIMEOUT after {timeout_seconds}s "
                f"({last_tokens:,} tokens so far)"
            )
        return _timed_out_result(
            platform_id, stage_name, last_tokens, resource_summary, timeout_seconds,
            tool_calls_seen=last_tool, deadline_hits_seen=deadline_hits,
        )
    except asyncio.CancelledError:
        # Kill the docker exec process and stop the container
        monitor.stop()
        proc.kill()
        await proc.wait()
        stderr_task.cancel()
        stop_container(platform_id, story_id)
        raise

    resource_summary = monitor.stop()

    # Parse result — extract the JSON object from stdout, ignoring any
    # stray output (library warnings, print statements) before/after it.
    raw = (
        stdout_data.decode("utf-8", errors="replace")
        if isinstance(stdout_data, bytes)
        else stdout_data
    )
    raw = raw.strip()

    if not raw:
        return StageResult(
            platform_id=platform_id,
            stage_name=stage_name,
            success=False,
            error_message="Container produced no output",
            resource_metrics=resource_summary.to_dict(),
        )

    # Find the outermost JSON object in stdout
    json_start = raw.find("{")
    json_end = raw.rfind("}")
    if json_start == -1 or json_end == -1:
        return StageResult(
            platform_id=platform_id,
            stage_name=stage_name,
            success=False,
            error_message=f"No JSON object in container output (length={len(raw)})",
            resource_metrics=resource_summary.to_dict(),
        )

    json_str = raw[json_start : json_end + 1]

    try:
        result_data = json.loads(json_str)
        stage_result = StageResult.from_dict(result_data)
        stage_result.resource_metrics = resource_summary.to_dict()
        return stage_result
    except Exception as e:
        # Log a snippet around the error position for debugging
        if isinstance(e, json.JSONDecodeError):
            pos = e.pos or 0
            snippet = json_str[max(0, pos - 80) : pos + 80]
            return StageResult(
                platform_id=platform_id,
                stage_name=stage_name,
                success=False,
                error_message=f"Failed to parse container JSON at char {pos}: {e.msg}\n...{snippet}...",
                resource_metrics=resource_summary.to_dict(),
            )
        return StageResult(
            platform_id=platform_id,
            stage_name=stage_name,
            success=False,
            error_message=f"Failed to parse container output: {e}",
            resource_metrics=resource_summary.to_dict(),
        )
