"""Results views: pass semantics, unscored platforms, per-repeat story rows."""

from datetime import datetime, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from desmet.dashboard import charts, data
from desmet.harness.metrics import StoryMetrics
from desmet.harness.store import ResultStore
from desmet.harness.story import StoryResult, StoryStatus
from desmet.webui import api


def _save(store: ResultStore, run_id: str, repeat_index: int) -> None:
    result = StoryResult(
        story_id="US-001",
        platform_id="langgraph",
        execution_id=f"langgraph_US-001_r{repeat_index}",
        status=StoryStatus.COMPLETED,
        start_time=datetime(2026, 3, 28, 9, 19, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 3, 28, 9, 22, 0, tzinfo=timezone.utc),
        wall_clock_seconds=10.0 + repeat_index,
        repeat_index=repeat_index,
    )
    store.save_execution(
        run_id, result, StoryMetrics.from_story_result(result, time_budget_seconds=300.0)
    )


@pytest.fixture
def two_repeats(tmp_path, monkeypatch):
    store = ResultStore(db_path=tmp_path / "test.duckdb")
    run_id = store.create_run()
    _save(store, run_id, 0)
    _save(store, run_id, 1)
    # Repeat 1 finished (status completed) but failed a stage; repeat 0 has a Langfuse id.
    store._conn.execute(
        "UPDATE executions SET stages_passed = (repeat_index = 0),"
        " overall_score = NULL, tests_run = 4, tests_passed = repeat_index + 2,"
        " langfuse_trace_id = CASE WHEN repeat_index = 0 THEN 'lf-0' END"
    )
    monkeypatch.setattr(data, "_get_store", lambda: store)
    monkeypatch.setattr(api, "_get_result_store", lambda: store)
    monkeypatch.setattr(api, "_load_run_trace", lambda *a: (None, False))
    yield store, run_id
    store.close()


def test_success_means_passed_every_stage_not_just_completed(two_repeats):
    _, run_id = two_repeats
    sms = data.load_results_raw(run_id)["platforms"]["langgraph"]["story_metrics"]
    by_repeat = {sm["repeat_index"]: sm for sm in sms}
    assert by_repeat[0]["success"] is True
    assert by_repeat[1]["success"] is False
    assert by_repeat[1]["completed"] is True
    assert (by_repeat[1]["tests_passed"], by_repeat[1]["tests_run"]) == (3, 4)


def test_unscored_platform_has_no_score_and_real_name(two_repeats):
    _, run_id = two_repeats
    p = data.load_results_raw(run_id)["platforms"]["langgraph"]
    assert p["overall_score"] is None
    assert p["platform_name"] == "LangGraph"


def test_overview_reports_unscored_as_null(two_repeats):
    _, run_id = two_repeats
    body = TestClient(api.app).get(f"/api/dashboard/overview?run_id={run_id}").json()
    assert body["platforms"][0]["overall_score"] is None


def test_story_detail_returns_one_row_per_repeat_with_keyed_traces(two_repeats):
    _, run_id = two_repeats
    body = TestClient(api.app).get(f"/api/dashboard/story/US-001?run_id={run_id}").json()
    rows = body["platforms"]
    assert [r["key"] for r in rows] == ["langgraph#0", "langgraph#1"]
    assert [r["repeat_count"] for r in rows] == [2, 2]
    assert [r["success"] for r in rows] == [True, False]
    assert body["langfuse_trace_ids"] == {"langgraph#0": "lf-0"}


def test_rankings_chart_labels_unscored_instead_of_zero_bar():
    df = pd.DataFrame([
        {"platform_id": "langgraph", "platform_name": "LangGraph", "overall_score": 3.2},
        {"platform_id": "crewai", "platform_name": "CrewAI", "overall_score": None},
    ])
    opt = charts.bar_platform_rankings(df)
    bars = opt["series"][0]["data"]
    assert opt["yAxis"]["data"][0] == "CrewAI"  # unscored at the bottom
    assert bars[0]["label"]["formatter"] == "not scored"
    assert bars[1]["value"] == 3.2


def test_radar_leaves_out_platforms_missing_a_dimension():
    opt = charts.radar_dimensions({
        "langgraph": {"autonomy": 3.0, "efficiency": 4.0},
        "crewai": {"autonomy": 2.0},
    })
    names = [s["name"] for s in opt["series"][0]["data"]]
    assert names == ["LangGraph"]
    assert "CrewAI" in opt["title"]["subtext"]
