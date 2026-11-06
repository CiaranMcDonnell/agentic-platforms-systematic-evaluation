"""Unit tests for desmet.dashboard.data helper functions."""
import pytest
from desmet.dashboard.data import get_rubric_dim_averages, SCORING_DIMENSIONS


def _make_data(platform_scored_stories: dict) -> dict:
    platforms = {}
    for pid, stories in platform_scored_stories.items():
        metrics = []
        for s in stories:
            sm: dict = {"story_id": f"story_{len(metrics)}", "scored": s.get("scored", True)}
            for dim in SCORING_DIMENSIONS:
                if dim in s:
                    sm[f"{dim}_score"] = s[dim]
            metrics.append(sm)
        platforms[pid] = {"platform_name": pid, "story_metrics": metrics}
    return {"platforms": platforms}


def test_all_scored_returns_averages():
    data = _make_data({
        "langgraph": [
            {"pipeline_completeness": 3, "tool_integration": 2, "error_recovery": 3,
             "time_efficiency": 2, "autonomy": 3, "trace_quality": 2},
            {"pipeline_completeness": 1, "tool_integration": 2, "error_recovery": 1,
             "time_efficiency": 2, "autonomy": 1, "trace_quality": 2},
        ]
    })
    result = get_rubric_dim_averages(data)
    assert "langgraph" in result
    assert result["langgraph"]["pipeline_completeness"] == 2.0
    assert result["langgraph"]["tool_integration"] == 2.0
    assert result["langgraph"]["autonomy"] == 2.0


def test_averages_every_recorded_value_whether_or_not_reviewed():
    # Most dimensions are filled automatically, so a story awaiting its
    # manual review still contributes them; missing values are skipped.
    data = _make_data({
        "crewai": [
            {"pipeline_completeness": 3, "scored": True},
            {"pipeline_completeness": 1, "scored": False},
        ]
    })
    result = get_rubric_dim_averages(data)
    assert result["crewai"]["pipeline_completeness"] == 2.0
    assert result["crewai"]["tool_integration"] is None


def test_unreviewed_story_still_reports_auto_dimensions():
    data = _make_data({
        "flowise": [{"pipeline_completeness": 2, "scored": False}]
    })
    result = get_rubric_dim_averages(data)
    assert result["flowise"]["pipeline_completeness"] == 2.0
    assert result["flowise"]["autonomy"] is None


def test_scored_means_the_manual_dimensions_are_set(tmp_path, monkeypatch):
    from desmet.dashboard import data as dash
    from desmet.harness.store import ResultStore

    store = ResultStore(tmp_path / "s.duckdb")
    run_id = store.create_run()
    insert = (
        "INSERT INTO executions (execution_id, run_id, platform_id, story_id, status, "
        "wall_clock_seconds, iterations, tool_calls, tokens_input, tokens_output, cost_usd, "
        "rubric_tool_integration, rubric_trace_quality, rubric_pipeline_completeness, "
        "rubric_autonomy) VALUES (?, ?, 'p', 'US-001', 'completed', 10.0, 5, 4, 100, 50, 0.01, "
        "3.0, 3.0, 3.0, ?)"
    )
    store._conn.execute(insert, ["auto-only", run_id, None])
    store._conn.execute(insert, ["reviewed-zero", run_id, 0.0])  # a genuine 0 is a score
    monkeypatch.setattr(dash, "_get_store", lambda: store)

    rows = {sm["execution_id"]: sm for sm in dash.load_results_raw(run_id)["platforms"]["p"]["story_metrics"]}
    assert rows["auto-only"]["scored"] is False  # auto dimensions alone are not a review
    assert rows["reviewed-zero"]["scored"] is True
    store.close()



def test_empty_platforms():
    result = get_rubric_dim_averages({"platforms": {}})
    assert result == {}


def test_all_six_dims_present():
    data = _make_data({
        "test": [{dim: 2 for dim in SCORING_DIMENSIONS}]
    })
    result = get_rubric_dim_averages(data)
    for dim in SCORING_DIMENSIONS:
        assert dim in result["test"]
        assert result["test"][dim] == 2.0


from fastapi.testclient import TestClient
from unittest.mock import patch


def test_scoring_matrix_endpoint_empty():
    """Matrix endpoint returns empty list when no results exist."""
    from desmet.webui.api import app
    client = TestClient(app)
    with patch("desmet.webui.api.load_results_raw", return_value={"platforms": {}}):
        resp = client.get("/api/dashboard/scoring/matrix")
    assert resp.status_code == 200
    body = resp.json()
    assert body["platforms"] == []
    assert "dimensions" in body


def test_scoring_matrix_endpoint_with_data():
    """Matrix endpoint returns correct structure and sorted order."""
    from desmet.dashboard.data import SCORING_DIMENSIONS
    from desmet.webui.api import app
    client = TestClient(app)

    fake_data = _make_data({
        "langgraph": [{dim: 3 for dim in SCORING_DIMENSIONS}],
        "crewai": [{dim: 1 for dim in SCORING_DIMENSIONS}],
    })
    with patch("desmet.webui.api.load_results_raw", return_value=fake_data):
        resp = client.get("/api/dashboard/scoring/matrix")
    assert resp.status_code == 200
    body = resp.json()
    # langgraph has higher total score, should come first
    assert body["platforms"][0]["platform_id"] == "langgraph"
    assert body["platforms"][0]["scores"]["pipeline_completeness"] == 3.0
    assert body["platforms"][0]["scored_count"] == 1
    assert body["dimensions"] == SCORING_DIMENSIONS


def test_framework_metrics_includes_cost_and_total_tokens():
    """Endpoint averages cost_usd and (tokens_input + tokens_output) per platform."""
    from desmet.webui.api import app
    client = TestClient(app)

    fake_data = {
        "platforms": {
            "langgraph": {
                "platform_name": "LangGraph",
                "story_metrics": [
                    {
                        "story_id": "s1",
                        "api_cost_usd": 0.10,
                        "tokens_input": 1000,
                        "tokens_output": 500,
                        "framework_metrics": {"tokens_per_stage": 300},
                    },
                    {
                        "story_id": "s2",
                        "api_cost_usd": 0.30,
                        "tokens_input": 2000,
                        "tokens_output": 1000,
                        "framework_metrics": {"tokens_per_stage": 500},
                    },
                ],
            }
        }
    }
    with patch("desmet.webui.api.load_results_raw", return_value=fake_data):
        resp = client.get("/api/dashboard/framework-metrics")

    assert resp.status_code == 200
    platforms = resp.json()["platforms"]
    assert len(platforms) == 1
    metrics = platforms[0]["metrics"]
    assert metrics["cost_usd"] == 0.2        # (0.10 + 0.30) / 2
    assert metrics["total_tokens"] == 2250.0  # ((1000+500) + (2000+1000)) / 2


def test_framework_metrics_cost_skips_missing():
    """Stories missing api_cost_usd are skipped when averaging cost."""
    from desmet.webui.api import app
    client = TestClient(app)

    fake_data = {
        "platforms": {
            "crewai": {
                "platform_name": "CrewAI",
                "story_metrics": [
                    {
                        "story_id": "s1",
                        "api_cost_usd": 0.20,
                        "tokens_input": 100,
                        "tokens_output": 50,
                        "framework_metrics": {"tokens_per_stage": 100},
                    },
                    {
                        "story_id": "s2",
                        # no api_cost_usd, no tokens
                        "framework_metrics": {"tokens_per_stage": 200},
                    },
                ],
            }
        }
    }
    with patch("desmet.webui.api.load_results_raw", return_value=fake_data):
        resp = client.get("/api/dashboard/framework-metrics")

    metrics = resp.json()["platforms"][0]["metrics"]
    assert metrics["cost_usd"] == 0.2      # only s1 contributed
    assert metrics["total_tokens"] == 150.0  # only s1 contributed


def test_framework_metrics_none_when_no_cost_data():
    """When no story has cost/token data, endpoint returns None for those keys."""
    from desmet.webui.api import app
    client = TestClient(app)

    fake_data = {
        "platforms": {
            "flowise": {
                "platform_name": "Flowise",
                "story_metrics": [
                    {
                        "story_id": "s1",
                        "framework_metrics": {"tokens_per_stage": 100},
                    }
                ],
            }
        }
    }
    with patch("desmet.webui.api.load_results_raw", return_value=fake_data):
        resp = client.get("/api/dashboard/framework-metrics")

    metrics = resp.json()["platforms"][0]["metrics"]
    assert metrics["cost_usd"] is None
    assert metrics["total_tokens"] is None


def test_story_availability_counts_repeats_and_trace_only_pairs():
    from desmet.dashboard.data import get_story_availability

    data = {
        "platforms": {
            "p": {
                "story_metrics": [
                    {"story_id": "US-001", "success": True, "scored": True, "wall_clock_seconds": 10,
                     "tokens_input": 100, "tokens_output": 50, "api_cost_usd": 0.2},
                    {"story_id": "US-001", "success": False, "scored": False, "wall_clock_seconds": 30,
                     "tokens_input": 300, "tokens_output": 150, "api_cost_usd": None},
                ]
            }
        }
    }
    out = get_story_availability(data, {("p", "US-001"), ("q", "US-002")})

    a = out["p"]["US-001"]
    assert (a["repeats"], a["passed"], a["scored"]) == (2, 1, 1)
    assert a["wall_clock_seconds"] == 20
    assert a["tokens"] == 300
    assert a["cost_usd"] == 0.2
    assert a["has_trace"] is True
    # Trace on disk but no row in this run.
    assert out["q"]["US-002"]["repeats"] == 0
    assert out["q"]["US-002"]["has_trace"] is True


def test_own_trace_file_resolves_foreign_paths_and_execution_ids(tmp_path, monkeypatch):
    from desmet.dashboard import data

    monkeypatch.setattr(data, "LOGS_DIR", tmp_path)
    pair = tmp_path / "p" / "US-001"
    pair.mkdir(parents=True)
    (pair / "p_US-001_r0_stages.json").write_text("{}", encoding="utf-8")
    (pair / "exec-7_stages.json").write_text("{}", encoding="utf-8")

    # Absolute path written inside a container: found by file name.
    sm = {"trace_path": "/app/results/logs/p/US-001/p_US-001_r0_stages.json"}
    assert data.own_trace_file(sm, "p", "US-001") == pair / "p_US-001_r0_stages.json"
    # No recorded path: found by the runner's execution-id file name.
    assert data.own_trace_file({"execution_id": "exec-7"}, "p", "US-001") == pair / "exec-7_stages.json"
    assert data.own_trace_file({"execution_id": "missing"}, "p", "US-001") is None


def test_story_availability_reports_unmatched_traces(tmp_path, monkeypatch):
    from desmet.dashboard import data

    monkeypatch.setattr(data, "LOGS_DIR", tmp_path)
    rows = {"platforms": {"p": {"story_metrics": [{"story_id": "US-001", "execution_id": "gone"}]}}}

    out = data.get_story_availability(rows, {("p", "US-001")})

    assert out["p"]["US-001"]["has_trace"] is True
    assert out["p"]["US-001"]["trace_matched"] is False


def test_passed_uses_stages_passed_and_falls_back_to_status():
    import pandas as pd
    from desmet.dashboard.data import _passed

    g = pd.DataFrame({
        "status": ["completed", "completed", "completed", "failed"],
        "stages_passed": [True, False, None, None],
    })
    assert _passed(g).tolist() == [True, False, True, False]
    assert _passed(g.drop(columns="stages_passed")).tolist() == [True, True, True, False]


def test_stage_call_counts_unknown_when_a_stage_timed_out():
    import pandas as pd
    from desmet.dashboard.data import _stage_call_counts

    stages = pd.DataFrame({
        "execution_id": ["a", "a", "b", "b"],
        "iterations": [10, 5, 4, None],
        "tokens_input": [1000, 500, 400, 9000],
    })
    out = _stage_call_counts(stages).set_index("execution_id")
    assert out.loc["a", "llm_calls"] == 15
    assert out.loc["a", "prompt_tokens_per_call"] == 100
    assert pd.isna(out.loc["b", "llm_calls"])
    # The timed-out stage's tokens are left out of the per-call ratio.
    assert out.loc["b", "prompt_tokens_per_call"] == 100


def test_criteria_rates_skip_executions_without_results():
    import pandas as pd
    from desmet.dashboard.data import get_criteria_rates

    df = pd.DataFrame({
        "platform_id": ["crewai", "crewai", "crewai", "langgraph"],
        "criteria_results": ['{"AC-1": true, "AC-2": false}', '{"AC-1": true, "AC-2": true}', None, None],
    })
    assert get_criteria_rates(df) == {"crewai": {"AC-1": (2, 2), "AC-2": (1, 2)}}


def test_pick_story_defaults_to_most_common():
    import pandas as pd
    from desmet.dashboard.data import pick_story

    df = pd.DataFrame({"story_id": ["US-001", "US-001", "US-010"]})
    assert pick_story(df, None) == "US-001"
    assert pick_story(df, "US-010") == "US-010"


def test_scoring_queue_groups_a_models_runs_and_numbers_repeats_across_them(tmp_path):
    from desmet.dashboard.data import get_scoring_queue
    from desmet.harness.store import ResultStore

    store = ResultStore(tmp_path / "q.duckdb")
    con = store._conn
    con.execute("INSERT INTO runs (run_id, started_at, model) VALUES "
                "('r1', '2026-11-06 10:00', 'm/sonnet'), ('r2', '2026-11-06 12:00', 'm/sonnet'), "
                "('r3', '2026-11-05 09:00', 'm/sonnet')")
    ex = ("INSERT INTO executions (execution_id, run_id, platform_id, story_id, status, repeat_index, "
          "wall_clock_seconds, cost_usd, criteria_results, rubric_autonomy) VALUES (?, ?, 'p', 'US-001', "
          "'completed', ?, 100.0, 0.5, '{\"AC-1\": true, \"AC-2\": false}', ?)")
    con.execute(ex, ["a", "r1", 0, None])   # ran
    con.execute(ex, ["b", "r1", 1, None])   # failed at setup: no stage rows
    con.execute(ex, ["c", "r2", 0, 2.0])    # ran, reviewed
    con.execute(ex, ["old", "r3", 0, None])  # another day
    st = "INSERT INTO stage_executions (execution_id, run_id, stage_name, success) VALUES (?, ?, ?, ?)"
    for eid, rid in (("a", "r1"), ("c", "r2")):
        for name, ok in (("requirements", True), ("codegen", True), ("testing", False), ("deploy", True)):
            con.execute(st, [eid, rid, name, ok])

    q = get_scoring_queue(store)  # default: the latest run's day
    assert q["day"] == "2026-11-06"
    assert [d["day"] for d in q["days"]] == ["2026-11-06", "2026-11-05"]
    (g,) = q["groups"]
    assert g["model"] == "m/sonnet" and g["runs"] == ["r1", "r2"]
    items = {i["execution_id"]: i for i in g["items"]}
    assert set(items) == {"a", "b", "c"}
    # Repeats numbered across the model's runs; the setup failure gets none.
    assert (items["a"]["repeat"], items["c"]["repeat"], items["b"]["repeat"]) == (1, 2, None)
    assert items["c"]["repeat_index"] == 0  # its own run's index, for the API
    assert items["b"]["ran"] is False and items["b"]["scored"] is False
    assert (items["a"]["stages_passed"], items["a"]["stages_run"]) == (3, 4)
    assert (items["a"]["criteria_met"], items["a"]["criteria_total"]) == (1, 2)
    assert items["c"]["scored"] is True and items["c"]["manual_scores"] == {"autonomy": 2.0}
    assert (g["to_score"], g["scored"]) == (1, 1)

    assert [i["execution_id"] for i in get_scoring_queue(store, "2026-11-05")["groups"][0]["items"]] == ["old"]
    store.close()
