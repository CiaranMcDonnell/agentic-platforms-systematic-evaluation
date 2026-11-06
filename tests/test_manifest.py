"""Tests for the run reproducibility manifest."""
from pathlib import Path

import pytest

from desmet import cost_calculator
from desmet.harness import manifest
from desmet.harness.manifest import collect_manifest
from desmet.harness.runner import RunnerConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(cost_calculator, "get_pricing", lambda: {})


def test_collect_manifest_keys():
    m = collect_manifest(RunnerConfig(execution_mode="container", deploy_mode="remote"), REPO_ROOT)
    assert set(m) == {"git_sha", "git_dirty", "provider", "deploy_mode", "execution_mode",
                      "stage_timeout_seconds", "story_timeout_multiplier",
                      "llm_call_deadline_seconds", "llm_deadline_retries",
                      "prompts_sha256", "pricing_snapshot"}
    assert m["deploy_mode"] == "remote" and len(m["prompts_sha256"]) == 64
    assert m["execution_mode"] == "container"
    assert m["stage_timeout_seconds"] is None
    # With no fixed cap, the cap rule (budget x multiplier) is recorded.
    assert m["story_timeout_multiplier"] == 1.5
    assert m["llm_call_deadline_seconds"] == 180.0
    assert m["llm_deadline_retries"] == 1
    assert m["pricing_snapshot"] is None


def test_git_unavailable_gives_none(tmp_path):
    m = collect_manifest(RunnerConfig(), tmp_path)  # not a git repository
    assert m["git_sha"] is None and m["git_dirty"] is None


def test_execution_mode_mixed_when_platforms_differ():
    cfg = RunnerConfig(execution_mode="container", platform_execution_modes={"b": "in_process"})
    assert collect_manifest(cfg, REPO_ROOT, ["a", "b"])["execution_mode"] == "mixed"
    assert collect_manifest(cfg, REPO_ROOT, ["a"])["execution_mode"] == "container"
    assert collect_manifest(cfg, REPO_ROOT, ["b"])["execution_mode"] == "in_process"


def test_pricing_snapshot_none_when_unavailable(monkeypatch):
    monkeypatch.setattr(cost_calculator, "get_pricing", lambda: {})
    assert cost_calculator.pricing_snapshot("gpt-x") is None


def test_pricing_snapshot_resolves_model(monkeypatch):
    monkeypatch.setattr(cost_calculator, "get_pricing", lambda: {"openai/gpt-x": (1e-6, 2e-6)})
    monkeypatch.setattr(cost_calculator, "_pricing_fetched_at", "2026-10-27T00:00:00+00:00")
    assert cost_calculator.pricing_snapshot("gpt-x") == {
        "resolved_model_id": "openai/gpt-x",
        "input_per_token": 1e-6,
        "output_per_token": 2e-6,
        "fetched_at": "2026-10-27T00:00:00+00:00",
    }
    assert cost_calculator.pricing_snapshot("unknown") is None


def test_git_dirty_ignores_untracked_files(tmp_path):
    import subprocess

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "a.py").write_text("x = 1")
    git("add", "a.py")
    # Throwaway fixture repo: no identity or signing from the global config.
    git("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
        "commit", "-qm", "init")

    (tmp_path / "notes.md").write_text("draft")  # untracked
    assert collect_manifest(RunnerConfig(), tmp_path)["git_dirty"] is False

    (tmp_path / "a.py").write_text("x = 2")  # tracked change
    assert collect_manifest(RunnerConfig(), tmp_path)["git_dirty"] is True
