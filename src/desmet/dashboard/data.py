"""
Data Access Layer for the DESMET Evaluation Dashboard.

Provides ALL data access for the dashboard: reading evaluation results,
platform configuration, story definitions, and trace files. Also handles
writing scores back to the results JSON.

Works directly with JSON dicts and pandas DataFrames to avoid coupling
with the harness dataclasses.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from desmet.harness.auto_rubric import MANUAL_DIMENSIONS
from desmet.harness.store import ResultStore

# Scoring constants from the canonical source; SCORING_RUBRIC is re-exported
# (api.py and test_scoring_constants import it from here).
from desmet.harness.story import SCORING_DIMENSIONS
from desmet.harness.story import SCORING_RUBRIC as SCORING_RUBRIC
from desmet.platforms_config import get_platforms_config

# ---------------------------------------------------------------------------
# Repository root discovery
# ---------------------------------------------------------------------------


def _find_repo_root() -> Path:
    """Walk up from this file's directory to find the repository root.

    The root is identified by the presence of ``pyproject.toml``.
    """
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "pyproject.toml").exists():
            return current
        current = current.parent
    # Fallback: assume four levels up from this file
    return Path(__file__).resolve().parent.parent.parent.parent


# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

REPO_ROOT = _find_repo_root()
RESULTS_DIR = REPO_ROOT / "results"
RESULTS_JSON = RESULTS_DIR / "evaluation_results.json"
CONFIG_YAML = REPO_ROOT / "config" / "platforms.yaml"
STORIES_DIR = REPO_ROOT / "data" / "stories"
LOGS_DIR = RESULTS_DIR / "logs"
FIGURES_DIR = RESULTS_DIR / "figures"

_store: ResultStore | None = None


def _get_store() -> ResultStore:
    """Lazily create a singleton ResultStore."""
    global _store
    if _store is None:
        _store = ResultStore(db_path=RESULTS_DIR / "desmet.duckdb")
    return _store


# ---------------------------------------------------------------------------
# Platform colours -- derived from config/platforms.yaml
# ---------------------------------------------------------------------------

def _build_category_colours() -> dict[str, dict[str, str]]:
    """Build ``{category: {platform_id: colour}}`` from platforms.yaml."""
    result: dict[str, dict[str, str]] = {}
    for pid, data in get_platforms_config().items():
        cat = data.get("category", "")
        colour = data.get("colour")
        if colour:
            result.setdefault(cat, {})[pid] = colour
    return result


CATEGORY_COLOURS: dict[str, dict[str, str]] = _build_category_colours()

# Build a flat lookup: platform_id -> colour
_PLATFORM_COLOUR_MAP: dict[str, str] = {
    pid: colour
    for cat_colours in CATEGORY_COLOURS.values()
    for pid, colour in cat_colours.items()
}


def get_platform_colour(platform_id: str) -> str:
    """Return the fixed hex colour for a platform, or a grey fallback."""
    return _PLATFORM_COLOUR_MAP.get(platform_id, "#999999")


def get_platform_colours(platform_ids: list[str]) -> dict[str, str]:
    """Return a mapping of platform_id -> hex colour for the given IDs."""
    return {pid: get_platform_colour(pid) for pid in platform_ids}


# ---------------------------------------------------------------------------
# Config loading (cached)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def load_platforms_config() -> list[dict[str, str]]:
    """Load platform definitions from ``config/platforms.yaml``.

    Returns a list of dicts, each with keys: id, name, category, runtime.
    Cached because this file never changes at runtime.
    """
    with open(CONFIG_YAML, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    return cfg.get("platforms", [])


def get_platform_name(platform_id: str) -> str:
    """Return the human-readable name for a platform, or the id as fallback."""
    for p in load_platforms_config():
        if p["id"] == platform_id:
            return p["name"]
    return platform_id


def get_platform_category(platform_id: str) -> str:
    """Return the category slug for a platform, or 'unknown'."""
    for p in load_platforms_config():
        if p["id"] == platform_id:
            return p["category"]
    return "unknown"


# ---------------------------------------------------------------------------
# Results loading (NOT cached -- always fresh for scoring updates)
# ---------------------------------------------------------------------------


def load_results_raw(run_id: str | None = None) -> dict[str, Any]:
    """Load evaluation results for a specific run.

    When *run_id* is ``None``, loads the most recent run. Falls back to
    the legacy JSON file when the DuckDB store has no data (e.g., for
    results produced before the store was introduced).
    """
    store = _get_store()
    target_id = run_id or store.latest_run_id()

    if target_id is None:
        # No runs in DB — fall back to legacy JSON
        if not RESULTS_JSON.exists():
            return {"platforms": {}}
        with open(RESULTS_JSON, encoding="utf-8") as fh:
            return json.load(fh)

    exec_df = store.get_executions(target_id)
    if exec_df.empty:
        # Run exists but no executions — return empty
        return {"platforms": {}, "run_id": target_id}

    # Reshape into the legacy dict format expected by downstream functions
    platforms: dict[str, Any] = {}
    for pid, group in exec_df.groupby("platform_id"):
        story_metrics = []
        passed = _passed(group)
        for idx, row in group.iterrows():
            sm: dict[str, Any] = {
                "story_id": row["story_id"],
                "repeat_index": _repeat_index(row),
                # Pin the execution to its own trace file and Langfuse trace,
                # so views never pick up another run's logs for the pair.
                "execution_id": _opt_str(row, "execution_id"),
                "trace_path": _opt_str(row, "trace_path"),
                "langfuse_trace_id": _opt_str(row, "langfuse_trace_id"),
                # Passed every stage, the same test as the completion rate;
                # "completed" only means the harness finished the execution.
                "success": bool(passed.loc[idx]),
                "completed": row["status"] == "completed",
                "tests_run": _opt_int(row, "tests_run"),
                "tests_passed": _opt_int(row, "tests_passed"),
                "wall_clock_seconds": row["wall_clock_seconds"],
                # NULL = unknown (timed-out stage), not 0.
                "iterations": None if pd.isna(row["iterations"]) else int(row["iterations"]),
                "tool_calls": int(row["tool_calls"] or 0),
                "tokens_input": int(row["tokens_input"] or 0),
                "tokens_output": int(row["tokens_output"] or 0),
                "api_cost_usd": row["cost_usd"],
                "pipeline_completeness_score": _rubric(row, "pipeline_completeness"),
                "tool_integration_score": _rubric(row, "tool_integration"),
                "error_recovery_score": _rubric(row, "error_recovery"),
                "trace_quality_score": _rubric(row, "trace_quality"),
                "time_efficiency_score": _rubric(row, "time_efficiency"),
                "autonomy_score": _rubric(row, "autonomy"),
                # Scored = the evaluator's dimensions are set (a genuine 0
                # counts); the other dimensions are filled automatically, so
                # their presence says nothing about the manual review.
                "scored": all(
                    _rubric(row, d) is not None for d in MANUAL_DIMENSIONS
                ),
            }
            fm_raw = row.get("framework_metrics")
            if pd.notna(fm_raw) and isinstance(fm_raw, str):
                sm["framework_metrics"] = json.loads(fm_raw)
            story_metrics.append(sm)

        # DESMET dimension scores — mean of each score_<dim> column across
        # the platform's executions.  Read straight from the store so the
        # radar chart has data without a separate computation pass.
        dimension_scores: list[dict[str, Any]] = []
        for dim in ("pipeline_completeness", "efficiency", "orchestration", "autonomy"):
            col = f"score_{dim}"
            if col in group.columns and group[col].notna().any():
                dimension_scores.append(
                    {"dimension": dim, "score": float(group[col].mean())}
                )

        platforms[str(pid)] = {
            "platform_id": str(pid),
            "platform_name": get_platform_name(str(pid)),
            "stories_total": len(group),
            "stories_completed": int(_passed(group).sum()),
            "stories_failed": int((~_passed(group)).sum()),
            # None = no execution scored yet, never a fabricated 0.
            "overall_score": float(group["overall_score"].mean()) if group["overall_score"].notna().any() else None,
            "story_metrics": story_metrics,
            "dimension_scores": dimension_scores,
        }

    run_df = store.get_run(target_id)
    started = run_df.iloc[0]["started_at"] if len(run_df) else None

    return {
        "evaluation_date": str(started) if started else None,
        "run_id": target_id,
        "platforms": platforms,
    }


def _passed(group: pd.DataFrame) -> pd.Series:
    """Whether each execution passed every stage.

    ``status`` is "completed" whenever the harness finished the execution,
    whatever its stages did, so it is only the fallback for rows recorded
    before ``stages_passed`` existed.
    """
    status_ok = group["status"] == "completed"
    if "stages_passed" not in group.columns:
        return status_ok
    passed = group["stages_passed"].astype("boolean")
    return passed.fillna(status_ok).astype(bool)


def save_results(data: dict[str, Any]) -> None:
    """Write evaluation results back.

    Delegates score updates to the store.  Also writes the legacy JSON
    file for backwards compatibility.
    """
    # Legacy file write
    RESULTS_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(RESULTS_JSON, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, default=str)


def get_platform_ids(data: dict[str, Any]) -> list[str]:
    """Return the sorted list of platform IDs present in the results."""
    return sorted(data.get("platforms", {}).keys())


def get_story_metrics_df(data: dict[str, Any]) -> pd.DataFrame:
    """Flatten all story_metrics across platforms into a single DataFrame.

    Adds ``platform_id`` and ``platform_name`` columns to each row.
    Returns an empty DataFrame (with expected columns) when there is no data.
    """
    rows: list[dict[str, Any]] = []
    for pid, pdata in data.get("platforms", {}).items():
        pname = pdata.get("platform_name", pid)
        for sm in pdata.get("story_metrics", []):
            row = dict(sm)  # shallow copy of the metric dict
            row["platform_id"] = pid
            row["platform_name"] = pname
            rows.append(row)
    if not rows:
        return pd.DataFrame(
            columns=pd.Index(["platform_id", "platform_name", "story_id"])
        )
    return pd.DataFrame(rows)


def get_dimension_scores_df(data: dict[str, Any]) -> pd.DataFrame:
    """Flatten dimension_scores across platforms into a single DataFrame.

    Each row has: platform_id, platform_name, dimension, score, plus any
    nested metrics expanded as individual columns.
    """
    rows: list[dict[str, Any]] = []
    for pid, pdata in data.get("platforms", {}).items():
        pname = pdata.get("platform_name", pid)
        for ds in pdata.get("dimension_scores", []):
            row: dict[str, Any] = {
                "platform_id": pid,
                "platform_name": pname,
                "dimension": ds.get("dimension", ""),
                "score": ds.get("score", 0.0),
            }
            # Expand nested metrics dict into top-level columns
            for mk, mv in ds.get("metrics", {}).items():
                row[mk] = mv
            rows.append(row)
    if not rows:
        return pd.DataFrame(
            columns=pd.Index(["platform_id", "platform_name", "dimension", "score"])
        )
    return pd.DataFrame(rows)


def get_platform_summary_df(data: dict[str, Any]) -> pd.DataFrame:
    """One-row-per-platform summary DataFrame.

    Columns: platform_id, platform_name, category, stories_total,
    stories_completed, completion_rate, overall_score.
    """
    rows: list[dict[str, Any]] = []
    for pid, pdata in data.get("platforms", {}).items():
        total = pdata.get("stories_total", 0)
        completed = pdata.get("stories_completed", 0)
        rows.append(
            {
                "platform_id": pid,
                "platform_name": pdata.get("platform_name", pid),
                "category": get_platform_category(pid),
                "stories_total": total,
                "stories_completed": completed,
                "completion_rate": (
                    completed / total if total > 0 else 0.0
                ),
                "overall_score": pdata.get("overall_score"),
            }
        )
    if not rows:
        return pd.DataFrame(
            columns=pd.Index([
                "platform_id",
                "platform_name",
                "category",
                "stories_total",
                "stories_completed",
                "completion_rate",
                "overall_score",
            ])
        )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Score writing
# ---------------------------------------------------------------------------


def update_story_scores(
    data: dict[str, Any],
    platform_id: str,
    story_id: str,
    scores: Mapping[str, float],
    notes: dict[str, str],
    repeat_index: int | None = None,
) -> dict[str, Any]:
    """Mutate *data* in-place: write dimension scores for a story.

    Only the record for *repeat_index* is written (records without a
    ``repeat_index`` count as repeat 0; ``None`` means 0).

    For each key in *scores* (e.g. ``"correctness"``), sets
    ``sm["correctness_score"] = value``.  Also stores *notes* under
    ``sm["scoring_notes"]`` and marks ``sm["scored"] = True``.

    Returns the (mutated) *data* dict for convenience.
    """
    platforms = data.get("platforms", {})
    pdata = platforms.get(platform_id, {})
    for sm in pdata.get("story_metrics", []):
        if sm.get("story_id") == story_id and (sm.get("repeat_index") or 0) == (repeat_index or 0):
            for dim, value in scores.items():
                sm[f"{dim}_score"] = value
            sm["scoring_notes"] = dict(notes)
            sm["scored"] = True
            break
    return data


def _repeat_index(row: Any) -> int:
    """Repeat index from an executions row; legacy NULL/NaN counts as 0."""
    val = row.get("repeat_index")
    return 0 if val is None or pd.isna(val) else int(val)


def _opt_str(row: Any, col: str) -> str | None:
    """String column from an executions row; NULL/NaN/empty means absent."""
    val = row.get(col)
    if val is None or pd.isna(val) or not str(val):
        return None
    return str(val)


def _opt_int(row: Any, col: str) -> int | None:
    """Integer column from an executions row; NULL/NaN/absent means unknown."""
    val = row.get(col)
    return None if val is None or pd.isna(val) else int(val)


def _rubric(row: Any, dim: str) -> float | None:
    """Rubric value from an executions row; NULL/NaN means unscored."""
    val = row.get(f"rubric_{dim}")
    return None if val is None or pd.isna(val) else float(val)


def is_story_scored(story_metrics: dict[str, Any]) -> bool:
    """Return True if a story_metrics dict has been manually scored."""
    return bool(story_metrics.get("scored", False))


def get_scoring_progress(
    data: dict[str, Any],
) -> dict[str, tuple[int, int]]:
    """Return per-platform scoring progress.

    Returns ``{platform_id: (scored_count, total_count)}``.
    """
    progress: dict[str, tuple[int, int]] = {}
    for pid, pdata in data.get("platforms", {}).items():
        metrics = pdata.get("story_metrics", [])
        scored = sum(1 for sm in metrics if is_story_scored(sm))
        progress[pid] = (scored, len(metrics))
    return progress


def get_rubric_dim_averages(
    data: dict[str, Any],
) -> dict[str, dict[str, float | None]]:
    """Per-platform average of each 6-dimension rubric score.

    Each dimension averages every story that has a value for it: most are
    filled automatically, so waiting for the manual review would hide them.
    Returns ``{platform_id: {dimension: avg_or_None}}``; None means no story
    has a value for that dimension yet.
    """
    result: dict[str, dict[str, float | None]] = {}
    for pid, pdata in data.get("platforms", {}).items():
        stories = pdata.get("story_metrics", [])
        avgs: dict[str, float | None] = {}
        for dim in SCORING_DIMENSIONS:
            values = [
                sm[f"{dim}_score"]
                for sm in stories
                if sm.get(f"{dim}_score") is not None
            ]
            avgs[dim] = round(sum(values) / len(values), 2) if values else None
        result[pid] = avgs
    return result


def get_story_availability(
    data: dict[str, Any],
    traced: set[tuple[str, str]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per platform and story: what the run holds and whether a trace exists.

    ``traced`` is the set of ``(platform_id, story_id)`` pairs with trace
    files on disk; a pair can have a trace without a row in this run (an
    earlier run's logs) and vice versa. Returns
    ``{platform_id: {story_id: summary}}`` where summary counts repeats,
    passes and scored repeats and averages time, tokens and cost.
    """
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for pid, pdata in data.get("platforms", {}).items():
        by_story: dict[str, list[dict[str, Any]]] = {}
        for sm in pdata.get("story_metrics", []):
            by_story.setdefault(str(sm["story_id"]), []).append(sm)
        for sid, rows in by_story.items():
            n = len(rows)
            costs = [float(r["api_cost_usd"]) for r in rows if r.get("api_cost_usd") is not None and not pd.isna(r["api_cost_usd"])]
            out.setdefault(str(pid), {})[sid] = {
                "repeats": n,
                "passed": sum(1 for r in rows if r.get("success")),
                "scored": sum(1 for r in rows if is_story_scored(r)),
                "wall_clock_seconds": sum(float(r.get("wall_clock_seconds") or 0) for r in rows) / n,
                "tokens": sum(int(r.get("tokens_input") or 0) + int(r.get("tokens_output") or 0) for r in rows) / n,
                "cost_usd": sum(costs) / len(costs) if costs else None,
                "has_trace": (str(pid), sid) in traced,
                # Every repeat's own trace file is on disk; otherwise the
                # views fall back to the pair's newest file from any run.
                "trace_matched": all(own_trace_file(r, str(pid), sid) for r in rows),
            }
    for pid, sid in traced:
        out.setdefault(pid, {}).setdefault(
            sid,
            {
                "repeats": 0,
                "passed": 0,
                "scored": 0,
                "wall_clock_seconds": None,
                "tokens": None,
                "cost_usd": None,
                "has_trace": True,
                "trace_matched": False,
            },
        )
    return out


def get_scoring_queue(store: Any, day: str | None = None) -> dict[str, Any]:
    """Every execution recorded on one day, grouped by model, for review.

    A model's executions can span several runs (a re-run after a fault),
    so repeats are numbered per model, platform and story across the
    day's runs in start order. *day* is ``YYYY-MM-DD``; the default is the
    day of the latest run. An execution with no stage rows failed before
    any agent ran (``ran`` False) and has nothing to review. ``scored``
    means the manual dimensions (``MANUAL_DIMENSIONS``) are set.
    """
    con = store._conn
    days = [
        {"day": str(d), "runs": int(n)}
        for d, n in con.execute(
            "SELECT CAST(started_at AS DATE) AS d, count(*) FROM runs "
            "GROUP BY d ORDER BY d DESC LIMIT 60"
        ).fetchall()
    ]
    if day is None:
        day = days[0]["day"] if days else None
    if day is None:
        return {"day": None, "days": [], "groups": []}

    rows = con.execute(
        """
        SELECT e.execution_id, e.run_id, r.model, r.started_at AS run_started,
               e.platform_id, e.story_id, e.repeat_index, e.started_at,
               e.criteria_results, e.wall_clock_seconds, e.cost_usd,
               """ + ", ".join(f"e.rubric_{d}" for d in MANUAL_DIMENSIONS) + """,
               count(s.stage_name) AS stages_run,
               count(*) FILTER (WHERE s.success) AS stages_passed
        FROM executions e
        JOIN runs r USING (run_id)
        LEFT JOIN stage_executions s USING (execution_id)
        WHERE CAST(r.started_at AS DATE) = ?
        GROUP BY ALL
        ORDER BY r.model, e.platform_id, e.story_id, r.started_at, e.repeat_index
        """,
        [day],
    ).fetchall()
    cols = [
        "execution_id", "run_id", "model", "run_started", "platform_id", "story_id",
        "repeat_index", "started_at", "criteria_results", "wall_clock_seconds", "cost_usd",
        *(f"rubric_{d}" for d in MANUAL_DIMENSIONS), "stages_run", "stages_passed",
    ]

    groups: dict[str, dict[str, Any]] = {}
    ordinal: dict[tuple[str, str, str], int] = {}
    for values in rows:
        r = dict(zip(cols, values))
        model = r["model"] or "unknown model"
        g = groups.setdefault(model, {"model": model, "runs": [], "items": [], "_starts": {}})
        g["_starts"].setdefault(r["run_id"], r["run_started"])
        ran = r["stages_run"] > 0
        key = (model, r["platform_id"], r["story_id"])
        if ran:
            ordinal[key] = ordinal.get(key, 0) + 1
        crit = json.loads(r["criteria_results"]) if r["criteria_results"] else {}
        manual = {
            d: (None if r[f"rubric_{d}"] is None or pd.isna(r[f"rubric_{d}"]) else float(r[f"rubric_{d}"]))
            for d in MANUAL_DIMENSIONS
        }
        g["items"].append({
            "execution_id": r["execution_id"],
            "run_id": r["run_id"],
            "platform_id": r["platform_id"],
            "platform_name": get_platform_name(r["platform_id"]),
            "story_id": r["story_id"],
            # Repeat within its own run (what the scoring API addresses) and
            # the 1-based repeat across the model's runs (what the UI shows).
            "repeat_index": int(r["repeat_index"] or 0),
            "repeat": ordinal[key] if ran else None,
            "ran": ran,
            "stages_run": int(r["stages_run"]),
            "stages_passed": int(r["stages_passed"]),
            "criteria_met": sum(1 for v in crit.values() if v),
            "criteria_total": len(crit),
            "wall_clock_seconds": None if r["wall_clock_seconds"] is None else float(r["wall_clock_seconds"]),
            "cost_usd": None if r["cost_usd"] is None or pd.isna(r["cost_usd"]) else float(r["cost_usd"]),
            "manual_scores": manual,
            "scored": ran and all(v is not None for v in manual.values()),
        })
    out = []
    for g in groups.values():
        starts = g.pop("_starts")
        g["runs"] = sorted(starts, key=lambda rid: starts[rid])  # start order
        reviewable = [i for i in g["items"] if i["ran"]]
        g["to_score"] = sum(1 for i in reviewable if not i["scored"])
        g["scored"] = sum(1 for i in reviewable if i["scored"])
        out.append(g)
    return {"day": day, "days": days, "manual_dimensions": list(MANUAL_DIMENSIONS), "groups": out}


# ---------------------------------------------------------------------------
# Trace loading
# ---------------------------------------------------------------------------


def list_traced_pairs() -> set[tuple[str, str]]:
    """Every ``(platform_id, story_id)`` with trace files under the logs dir."""
    if not LOGS_DIR.is_dir():
        return set()
    return {
        (p.name, s.name)
        for p in LOGS_DIR.iterdir()
        if p.is_dir()
        for s in p.iterdir()
        if s.is_dir() and (any(s.glob("*_stages.json")) or any(s.glob("*_trace.json")))
    }


def list_trace_files(platform_id: str, story_id: str) -> list[Path]:
    """List all trace JSON files for a given platform/story pair.

    Looks in ``results/logs/{platform_id}/{story_id}/`` for files matching
    ``*_trace.json``.  Returns an empty list if the directory does not exist.
    """
    trace_dir = LOGS_DIR / platform_id / story_id
    if not trace_dir.is_dir():
        return []
    files = sorted(trace_dir.glob("*_stages.json"))
    if not files:
        files = sorted(trace_dir.glob("*_trace.json"))
    return files


def own_trace_file(story_metric: dict[str, Any], platform_id: str, story_id: str) -> Path | None:
    """The trace file an execution row recorded, if it is still on disk.

    ``trace_path`` is written by whichever process ran the story, so it may
    be relative, or absolute inside a container; when it does not resolve
    as written, the same file name is looked up in the pair's logs folder.
    """
    pair_dir = LOGS_DIR / platform_id / story_id
    candidates: list[Path] = []
    raw = story_metric.get("trace_path")
    if raw:
        path = Path(str(raw))
        candidates += [path] if path.is_absolute() else [REPO_ROOT / path, LOGS_DIR / path]
        candidates.append(pair_dir / path.name)
    # The runner names the file after the execution, so that finds it too.
    if story_metric.get("execution_id"):
        candidates.append(pair_dir / f"{story_metric['execution_id']}_stages.json")
    return next((c for c in candidates if c.is_file()), None)


def load_trace(trace_path: Path) -> dict[str, Any]:
    """Load a single trace file and return its contents as a dict."""
    with open(trace_path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Repeats and cross-run comparison
# ---------------------------------------------------------------------------

#: Per-execution measures the spread chart can plot: column -> axis label.
SPREAD_METRICS: dict[str, str] = {
    "tokens_total": "Tokens",
    "cost_usd": "Cost (USD)",
    "wall_clock_seconds": "Wall clock (s)",
    "llm_calls": "LLM calls",
    "prompt_tokens_per_call": "Prompt tokens per LLM call",
}


def _stage_call_counts(stages: pd.DataFrame) -> pd.DataFrame:
    """Per execution: LLM calls (None if any stage's count is unknown) and
    prompt tokens per call over the stages whose count is known."""
    rows = []
    for eid, g in stages.groupby("execution_id"):
        calls = pd.to_numeric(g["iterations"], errors="coerce")
        known = calls.notna() & (calls > 0)
        tokens = pd.to_numeric(g["tokens_input"], errors="coerce")
        rows.append({
            "execution_id": eid,
            "llm_calls": None if calls.isna().any() else float(calls.sum()),
            "prompt_tokens_per_call": (
                float(tokens[known].sum() / calls[known].sum()) if known.any() else None
            ),
        })
    return pd.DataFrame(rows, columns=["execution_id", "llm_calls", "prompt_tokens_per_call"])


def get_execution_frame(run_ids: list[str]) -> pd.DataFrame:
    """One row per execution across *run_ids*, with each run's model and the
    measures in SPREAD_METRICS (NaN = unknown, never 0).

    Runs recorded before per-stage rows existed fall back to the
    execution's own iteration count, which is its LLM-call count.
    """
    store = _get_store()
    frames = []
    for rid in run_ids:
        ex = store.get_executions(rid)
        if ex.empty:
            continue
        run = store.get_run(rid)
        ex = ex.assign(model=run.iloc[0]["model"] if len(run) else None)
        calls = _stage_call_counts(store.get_stage_executions(rid))
        ex = ex.merge(calls, on="execution_id", how="left")
        no_stages = ~ex["execution_id"].isin(calls["execution_id"])
        legacy_calls = pd.to_numeric(ex["iterations"], errors="coerce")
        ex.loc[no_stages, "llm_calls"] = legacy_calls[no_stages]
        ex.loc[no_stages, "prompt_tokens_per_call"] = (
            pd.to_numeric(ex["tokens_input"], errors="coerce") / legacy_calls.where(legacy_calls > 0)
        )[no_stages]
        frames.append(ex)
    if not frames:
        return pd.DataFrame(columns=["run_id", "model", "platform_id", "story_id", *SPREAD_METRICS])
    df = pd.concat(frames, ignore_index=True)
    df["tokens_total"] = (
        pd.to_numeric(df["tokens_input"], errors="coerce")
        + pd.to_numeric(df["tokens_output"], errors="coerce")
    )
    for col in SPREAD_METRICS:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["platform_name"] = df["platform_id"].map(get_platform_name)
    return df


def pick_story(df: pd.DataFrame, story_id: str | None) -> str | None:
    """The story to chart: *story_id* if given, else the most common one.

    Repeats of different stories are never pooled into one spread.
    """
    if story_id or df.empty:
        return story_id
    return str(df["story_id"].value_counts().idxmax())


def get_criteria_rates(df: pd.DataFrame) -> dict[str, dict[str, tuple[int, int]]]:
    """``{platform_id: {criterion: (met, executions)}}`` from criteria_results.

    Executions without acceptance results are left out, not counted as fails.
    """
    out: dict[str, dict[str, tuple[int, int]]] = {}
    if "criteria_results" not in df.columns:
        return out
    for pid, g in df.groupby("platform_id"):
        results = [json.loads(r) for r in g["criteria_results"] if isinstance(r, str) and r]
        if not results:
            continue
        crits = sorted({k for r in results for k in r})
        out[str(pid)] = {
            c: (sum(1 for r in results if r.get(c) is True), sum(1 for r in results if c in r))
            for c in crits
        }
    return out
