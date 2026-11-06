"""Tests for the paper's aggregation script (docs/paper/data/summarise.py)."""

import importlib.util
import json
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "docs" / "paper" / "data" / "summarise.py"
_spec = importlib.util.spec_from_file_location("paper_summarise", _PATH)
summarise_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(summarise_mod)

STAGES = summarise_mod.STAGES


def _exec(eid, repeat, tokens_in, cost, criteria, llm_calls="", platform="langgraph"):
    return {
        "label": "m/US-001", "execution_id": eid, "platform_id": platform, "story_id": "US-001",
        "repeat_index": str(repeat), "tokens_input": str(tokens_in), "tokens_output": "100",
        "cost_usd": str(cost), "wall_clock_seconds": "10.0", "llm_calls": str(llm_calls),
        "criteria_results": json.dumps(criteria), "tests_run": "5", "tests_failed": "0",
        "deploy_healthy": "True", "stages_passed": "True",
    }


def _stage(eid, name, tokens_in, calls, success=True, cause=""):
    return {
        "execution_id": eid, "stage_name": name, "tokens_input": str(tokens_in),
        "tokens_output": "25", "cost_usd": "0.01", "wall_clock_seconds": "2.5",
        "llm_calls": "" if calls is None else str(calls), "failure_cause": cause,
        "success": str(success),
    }


class TestStat:
    def test_median_and_range_skip_unknown(self):
        s = summarise_mod.stat([3.0, None, 1.0, 10.0])
        assert s == {"n": 3, "values": [3.0, None, 1.0, 10.0], "median": 3.0, "min": 1.0, "max": 10.0}

    def test_all_unknown(self):
        assert summarise_mod.stat([None])["median"] is None


class TestFailureCause:
    def test_precedence(self):
        fc = summarise_mod.failure_cause
        assert fc(True, True, True) is None
        assert fc(False, True, True) == "timeout"
        assert fc(False, False, True) == "budget"
        assert fc(False, False, False) == "task"
        assert fc(False, None, None) == "task"


class TestSummarise:
    def _data(self):
        execs = [
            _exec("a", 0, 1000, 0.10, {"AC-1": True, "AC-2": True}, 8),
            _exec("b", 1, 3000, 0.30, {"AC-1": True, "AC-2": False}, ""),
            _exec("c", 2, 2000, 0.20, {"AC-1": True, "AC-2": True}, 8),
        ]
        stages = []
        for eid in "ac":
            stages += [_stage(eid, st, 100, 2) for st in STAGES]
        stages += [_stage("b", st, 100, 2) for st in STAGES[:2]]
        stages += [_stage("b", "testing", 5000, None, False, "timeout"),
                   _stage("b", "deploy", 100, 2, False, "task")]
        return execs, stages, {"m/US-001": {"model": "x/model"}}

    def test_cell_statistics(self):
        cell = summarise_mod.summarise(*self._data())["cells"][0]
        assert cell["model"] == "x/model"
        assert cell["repeats"] == 3
        assert cell["tokens_total"]["values"] == [1100, 3100, 2100]
        assert cell["tokens_total"]["median"] == 2100
        assert cell["llm_calls"]["n"] == 2

    def test_correctness_and_cost_efficiency(self):
        cell = summarise_mod.summarise(*self._data())["cells"][0]
        c = cell["correctness"]
        assert (c["criteria_met"], c["criteria_total"], c["passing_executions"]) == (5, 6, 2)
        assert c["per_criterion"] == {"AC-1": 3, "AC-2": 2}
        assert abs(cell["cost_efficiency"]["cost_per_criterion_met"] - 0.6 / 5) < 1e-9
        assert abs(cell["cost_efficiency"]["cost_per_passing_execution"] - 0.3) < 1e-9

    def test_failures_and_prompt_tokens_per_call(self):
        cell = summarise_mod.summarise(*self._data())["cells"][0]
        assert cell["failures"] == {"timeout": 1, "budget": 0, "task": 1}
        assert cell["stages"]["testing"]["failures"]["timeout"] == 1
        # The timed-out stage's unknown call count leaves it out of per-call tokens.
        assert cell["stages"]["testing"]["prompt_tokens_per_call"]["values"] == [50.0, None, 50.0]
        assert cell["prompt_tokens_per_call"]["values"] == [50.0, 50.0, 50.0]

    def test_cells_split_by_platform(self):
        execs, stages, runs = self._data()
        execs.append(_exec("d", 0, 500, 0.05, {"AC-1": False}, platform="crewai"))
        cells = summarise_mod.summarise(execs, stages, runs)["cells"]
        assert [c["platform_id"] for c in cells] == ["crewai", "langgraph"]
        assert cells[0]["stages"]["requirements"]["tokens_total"]["values"] == [None]


class TestRankAgreement:
    def test_ties_get_average_rank(self):
        assert summarise_mod._ranks({"a": 1.0, "b": 2.0, "c": 2.0, "d": 5.0}) == {
            "a": 1.0, "b": 2.5, "c": 2.5, "d": 4.0,
        }

    def test_chi2_upper_tail_matches_known_values(self):
        # chi-square sf: df=2 -> exp(-x/2); df=4, x=9.488 -> 0.05
        assert abs(summarise_mod._chi2_sf_even_df(3.0, 2) - 0.22313016) < 1e-6
        assert abs(summarise_mod._chi2_sf_even_df(9.487729, 4) - 0.05) < 1e-6
        assert summarise_mod._chi2_sf_even_df(3.0, 3) is None

    @staticmethod
    def _cells(medians):
        metrics = ("cost_usd", "wall_clock_seconds", "llm_calls", "tokens_total")
        return [
            {"label": label, "platform_id": p} | {m: {"median": v} for m in metrics}
            for label, row in medians.items() for p, v in row.items()
        ]

    def test_identical_rankings_give_w_one(self):
        row = {"p1": 1.0, "p2": 2.0, "p3": 3.0, "p4": 4.0, "p5": 5.0}
        out = summarise_mod.rank_agreement(self._cells({"m1": row, "m2": row, "m3": row}))
        cost = out["metrics"]["cost_usd"]
        assert cost["kendall_w"] == 1.0
        assert cost["friedman_chi2"] == 12.0  # m (n - 1) W
        assert cost["mean_rank"] == {"p1": 1.0, "p2": 2.0, "p3": 3.0, "p4": 4.0, "p5": 5.0}

    def test_partial_agreement(self):
        out = summarise_mod.rank_agreement(self._cells({
            "m1": {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5},
            "m2": {"a": 1, "b": 3, "c": 2, "d": 4, "e": 5},
            "m3": {"a": 1, "b": 2, "c": 4, "d": 3, "e": 5},
        }))
        w = out["metrics"]["cost_usd"]["kendall_w"]
        # rank sums 3,7,9,11,15 -> S = 80; W = 12 S / (9 * 120)
        assert abs(w - 12 * 80 / (9 * 120)) < 1e-12

    def test_missing_median_or_single_label_gives_none(self):
        cells = self._cells({"m1": {"a": 1, "b": 2}, "m2": {"a": 1, "b": None}})
        assert summarise_mod.rank_agreement(cells)["metrics"]["cost_usd"] is None
        assert summarise_mod.rank_agreement(self._cells({"m1": {"a": 1, "b": 2}}))["metrics"]["cost_usd"] is None


class TestFrameworkSignals:
    def test_cell_reports_tools_memory_redundancy_and_limits(self):
        e = _exec("e1", 0, 1000, 0.1, {"AC-1": True}, llm_calls="10")
        e |= {
            "tool_calls": "15", "resource_peak_memory_bytes": str(512 * 2**20),
            "framework_metrics": json.dumps({"redundant_tool_call_rate": 0.25, "llm_deadline_hits": 2}),
        }
        stages = [_stage("e1", st, 250, 2) for st in STAGES]
        stages[2]["budget_exhausted"] = "True"
        cell = summarise_mod.summarise([e], stages, {})["cells"][0]
        assert cell["tool_calls"]["median"] == 15
        assert cell["tool_calls_per_llm_call"]["median"] == 1.5
        assert cell["peak_memory_mb"]["median"] == 512
        assert cell["redundant_tool_call_rate"]["median"] == 0.25
        assert cell["llm_deadline_hits"] == 2
        assert cell["budget_exhausted_stages"] == 1

    def test_missing_signals_are_unknown_not_zero(self):
        cell = summarise_mod.summarise(
            [_exec("e1", 0, 1000, 0.1, {"AC-1": True}, llm_calls="10")],
            [_stage("e1", st, 250, 2) for st in STAGES], {},
        )["cells"][0]
        assert cell["tool_calls"]["median"] is None
        assert cell["peak_memory_mb"]["median"] is None
        assert cell["llm_deadline_hits"] == 0
