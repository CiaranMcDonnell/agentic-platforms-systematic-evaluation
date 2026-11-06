"""Aggregate the exported executions into the tables the paper reports.

Usage:
    python summarise.py RESULTS_DIR

RESULTS_DIR holds results-reported.csv, results-stages.csv and
reported-runs.json (the artifact's results/ directory).  The summary is
written to RESULTS_DIR/summary.json.  extract_reported_runs.py calls
summarise() directly and writes docs/paper/data/summary.json.  Standard library only, so the artifact can be
re-aggregated without the result store or the harness installed.

Every statistic is per (run label, platform): the median and range over
the repeats, with the per-repeat values kept so figures can plot points.
Unknown counts (a timed-out stage's LLM calls) are left out of a statistic,
never read as 0; ``n`` on each statistic says how many values it covers.

Definitions:
- A *passing* execution meets every hidden acceptance criterion.
- A stage's failure cause is ``timeout`` if the harness stopped it at the
  stage timeout, otherwise ``budget`` if it ran out of LLM calls, otherwise
  ``task`` (the stage ran to completion and failed its check).
- Prompt tokens per LLM call is tokens_input / llm_calls over the stages
  whose call count is known: how much context each call resends.
"""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

STAGES = ["requirements", "codegen", "testing", "deploy"]
CAUSES = ["timeout", "budget", "task"]


def _int(v: str | None) -> int | None:
    return None if v in (None, "") else int(float(v))


def _float(v: str | None) -> float | None:
    return None if v in (None, "") else float(v)


def _bool(v: str | None) -> bool | None:
    if v in (None, ""):
        return None
    return str(v).strip().lower() in ("true", "1")


def stat(values: list[float | None]) -> dict:
    """Median, range and per-repeat values; ``None`` entries are unknown."""
    known = [v for v in values if v is not None]
    out: dict = {"n": len(known), "values": values}
    if not known:
        return out | {"median": None, "min": None, "max": None}
    return out | {"median": statistics.median(known), "min": min(known), "max": max(known)}


def failure_cause(success: bool | None, timed_out: bool | None, budget: bool | None) -> str | None:
    if success:
        return None
    if timed_out:
        return "timeout"
    if budget:
        return "budget"
    return "task"


def per_call(tokens: int | None, calls: int | None) -> float | None:
    return tokens / calls if tokens is not None and calls else None


def load(exec_csv: Path, stage_csv: Path, runs_json: Path) -> tuple[list[dict], list[dict], dict]:
    with exec_csv.open(newline="", encoding="utf-8") as fh:
        execs = list(csv.DictReader(fh))
    with stage_csv.open(newline="", encoding="utf-8") as fh:
        stages = list(csv.DictReader(fh))
    runs = json.loads(runs_json.read_text(encoding="utf-8"))
    return execs, stages, runs


def summarise(execs: list[dict], stages: list[dict], runs: dict) -> dict:
    stages_by_exec: dict[str, dict[str, dict]] = defaultdict(dict)
    for s in stages:
        stages_by_exec[s["execution_id"]][s["stage_name"]] = s

    cells: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in execs:
        cells[(e["label"], e["platform_id"])].append(e)

    out_cells = []
    for (label, platform), rows in sorted(cells.items()):
        rows.sort(key=lambda r: (r["story_id"], _int(r["repeat_index"]) or 0))
        out_cells.append(_cell(label, platform, rows, stages_by_exec, runs.get(label, {})))

    return {
        "definitions": {
            "passing": "every hidden acceptance criterion met",
            "failure_cause": "timeout > budget > task, per failed stage",
            "prompt_tokens_per_call": "tokens_input / llm_calls over stages with a known call count",
            "statistics": "median and range over repeats; values lists each repeat (null = unknown)",
            "rank_agreement": "per metric: platforms ranked by median within each label (1 = lowest, "
                              "ties averaged); Kendall's W across labels, Friedman chi-square on "
                              "platforms-1 df",
        },
        "cells": out_cells,
        "rank_agreement": rank_agreement(out_cells),
    }


RANKED_METRICS = ["cost_usd", "wall_clock_seconds", "llm_calls", "tokens_total"]


def _ranks(values: dict[str, float]) -> dict[str, float]:
    """Ascending ranks, 1 = lowest; ties get their average rank."""
    order = sorted(values, key=values.get)
    out: dict[str, float] = {}
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in order[i:j + 1]:
            out[k] = (i + j) / 2 + 1
        i = j + 1
    return out


def _chi2_sf_even_df(x: float, df: int) -> float | None:
    """Upper tail of chi-square for even df (exact closed form)."""
    if df <= 0 or df % 2:
        return None
    term = total = 1.0
    for i in range(1, df // 2):
        term *= (x / 2) / i
        total += term
    return math.exp(-x / 2) * total


def rank_agreement(cells: list[dict]) -> dict:
    """Do the labels (models) rank the platforms the same way?"""
    labels = sorted({c["label"] for c in cells})
    platforms = sorted({c["platform_id"] for c in cells})
    out: dict = {"labels": labels, "platforms": platforms, "metrics": {}}
    for metric in RANKED_METRICS:
        med = {(c["label"], c["platform_id"]): c[metric]["median"] for c in cells}
        if len(labels) < 2 or any(med.get((l, p)) is None for l in labels for p in platforms):
            out["metrics"][metric] = None
            continue
        ranks = {l: _ranks({p: med[(l, p)] for p in platforms}) for l in labels}
        m, n = len(labels), len(platforms)
        sums = {p: sum(ranks[l][p] for l in labels) for p in platforms}
        mean_sum = sum(sums.values()) / n
        s = sum((v - mean_sum) ** 2 for v in sums.values())
        w = 12 * s / (m**2 * (n**3 - n))
        chi2 = m * (n - 1) * w
        out["metrics"][metric] = {
            "kendall_w": w,
            "friedman_chi2": chi2,
            "df": n - 1,
            "p": _chi2_sf_even_df(chi2, n - 1),
            "ranks": ranks,
            "mean_rank": {p: sums[p] / m for p in platforms},
        }
    return out


def _cell(label: str, platform: str, rows: list[dict], stages_by_exec: dict, run: dict) -> dict:
    tokens, cost, wall, calls, ppc = [], [], [], [], []
    crit_met = crit_total = passing = tests_green = deploy_ok = stages_ok = 0
    criteria: dict[str, int] = Counter()
    causes: Counter = Counter()
    per_stage: dict[str, dict[str, list]] = {
        st: defaultdict(list) for st in STAGES
    }
    stage_causes: dict[str, Counter] = {st: Counter() for st in STAGES}

    tools, tools_per_call, mem_mb, redundant = [], [], [], []
    deadline_hits = budget_stages = 0

    for r in rows:
        tin, tout = _int(r["tokens_input"]), _int(r["tokens_output"])
        tokens.append(tin + tout if tin is not None and tout is not None else None)
        cost.append(_float(r["cost_usd"]))
        wall.append(_float(r["wall_clock_seconds"]))
        calls.append(_int(r["llm_calls"]))
        tc = _int(r.get("tool_calls"))
        tools.append(tc)
        tools_per_call.append(tc / calls[-1] if tc is not None and calls[-1] else None)
        mem = _float(r.get("resource_peak_memory_bytes"))
        mem_mb.append(mem / 2**20 if mem is not None else None)
        fm = json.loads(r["framework_metrics"]) if r.get("framework_metrics") else {}
        rtc = fm.get("redundant_tool_call_rate")
        redundant.append(float(rtc) if rtc is not None else None)
        deadline_hits += int(fm.get("llm_deadline_hits") or 0)
        budget_stages += sum(
            _bool(s.get("budget_exhausted")) is True
            for s in stages_by_exec.get(r["execution_id"], {}).values()
        )

        results = json.loads(r["criteria_results"]) if r["criteria_results"] else {}
        met = [k for k, v in results.items() if v is True]
        crit_met += len(met)
        crit_total += len(results)
        criteria.update({k: 0 for k in results})
        criteria.update(met)
        passing += bool(results) and len(met) == len(results)
        tests_green += (_int(r["tests_run"]) or 0) > 0 and _int(r["tests_failed"]) == 0
        deploy_ok += _bool(r["deploy_healthy"]) is True
        stages_ok += _bool(r["stages_passed"]) is True

        known_in = known_calls = 0
        for st in STAGES:
            s = stages_by_exec.get(r["execution_id"], {}).get(st)
            acc = per_stage[st]
            if s is None:
                for k in ("tokens_total", "tokens_input", "cost_usd", "wall_clock_seconds",
                          "llm_calls", "prompt_tokens_per_call"):
                    acc[k].append(None)
                continue
            sin, sout, sc = _int(s["tokens_input"]), _int(s["tokens_output"]), _int(s["llm_calls"])
            acc["tokens_total"].append(sin + sout if sin is not None and sout is not None else None)
            acc["tokens_input"].append(sin)
            acc["cost_usd"].append(_float(s["cost_usd"]))
            acc["wall_clock_seconds"].append(_float(s["wall_clock_seconds"]))
            acc["llm_calls"].append(sc)
            acc["prompt_tokens_per_call"].append(per_call(sin, sc))
            if sin is not None and sc:
                known_in += sin
                known_calls += sc
            cause = s["failure_cause"] or None
            if cause:
                causes[cause] += 1
                stage_causes[st][cause] += 1
        ppc.append(per_call(known_in, known_calls))

    n = len(rows)
    total_cost = sum(c for c in cost if c is not None)
    total_tokens = sum(t for t in tokens if t is not None)
    return {
        "label": label,
        "model": run.get("model"),
        "platform_id": platform,
        "stories": sorted({r["story_id"] for r in rows}),
        "repeats": n,
        "tokens_total": stat(tokens),
        "cost_usd": stat(cost),
        "wall_clock_seconds": stat(wall),
        "llm_calls": stat(calls),
        "prompt_tokens_per_call": stat(ppc),
        "tool_calls": stat(tools),
        "tool_calls_per_llm_call": stat(tools_per_call),
        "peak_memory_mb": stat(mem_mb),
        "redundant_tool_call_rate": stat(redundant),
        "llm_deadline_hits": deadline_hits,
        "budget_exhausted_stages": budget_stages,
        "correctness": {
            "criteria_met": crit_met,
            "criteria_total": crit_total,
            "criteria_rate": crit_met / crit_total if crit_total else None,
            "passing_executions": passing,
            "tests_green_executions": tests_green,
            "deploy_healthy_executions": deploy_ok,
            "stages_passed_executions": stages_ok,
            "executions": n,
            "per_criterion": {k: criteria[k] for k in sorted(criteria)},
        },
        "cost_efficiency": {
            "cost_per_criterion_met": total_cost / crit_met if crit_met else None,
            "cost_per_passing_execution": total_cost / passing if passing else None,
            "tokens_per_passing_execution": total_tokens / passing if passing else None,
        },
        "failures": {c: causes[c] for c in CAUSES},
        "stages": {
            st: {k: stat(v) for k, v in per_stage[st].items()}
            | {"failures": {c: stage_causes[st][c] for c in CAUSES}}
            for st in STAGES
        },
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.split("\n\n")[1])
        return 2
    results_dir = Path(argv[1])
    execs, stages, runs = load(
        results_dir / "results-reported.csv",
        results_dir / "results-stages.csv",
        results_dir / "reported-runs.json",
    )
    out = results_dir / "summary.json"
    out.write_text(json.dumps(summarise(execs, stages, runs), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(execs)} executions, {len(stages)} stage rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
