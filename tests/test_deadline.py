"""Total-time deadline per LLM call (adapters/_shared/deadline.py)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from desmet.adapters._shared import deadline as dl


@pytest.fixture(autouse=True)
def _reset_hits():
    dl.reset_deadline_hits()
    yield
    dl.reset_deadline_hits()


class _AsyncTrickle(httpx.AsyncByteStream):
    """Keep-alive style body: a byte every *gap* seconds, then the payload."""

    def __init__(self, n: int, gap: float, payload: bytes) -> None:
        self.n, self.gap, self.payload = n, gap, payload

    async def __aiter__(self):
        for _ in range(self.n):
            await asyncio.sleep(self.gap)
            yield b" "
        yield self.payload


class _SyncTrickle(httpx.SyncByteStream):
    def __init__(self, n: int, gap: float, payload: bytes) -> None:
        self.n, self.gap, self.payload = n, gap, payload

    def __iter__(self):
        for _ in range(self.n):
            time.sleep(self.gap)
            yield b" "
        yield self.payload


class _Inner(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """Serves one response per call from *plans*: (keep-alive bytes, gap)."""

    def __init__(self, plans: list[tuple[int, float]]) -> None:
        self.plans = list(plans)
        self.calls = 0

    def _plan(self):
        n, gap = self.plans[min(self.calls, len(self.plans) - 1)]
        self.calls += 1
        return n, gap

    async def handle_async_request(self, request):
        n, gap = self._plan()
        return httpx.Response(200, stream=_AsyncTrickle(n, gap, b'{"ok": true}'))

    def handle_request(self, request):
        n, gap = self._plan()
        return httpx.Response(200, stream=_SyncTrickle(n, gap, b'{"ok": true}'))


def test_deadline_exceeded_is_a_read_timeout():
    """The OpenAI SDK maps httpx.TimeoutException to APITimeoutError."""
    assert issubclass(dl.LLMCallDeadlineExceeded, httpx.ReadTimeout)


async def test_async_fast_call_passes_through():
    inner = _Inner([(2, 0.01)])
    async with httpx.AsyncClient(transport=dl.DeadlineTransport(inner, 1.0, 1)) as c:
        r = await c.post("http://llm/v1/chat/completions", json={})
    assert r.json() == {"ok": True}
    assert inner.calls == 1
    assert dl.deadline_hits() == 0


async def test_async_trickling_call_is_cut_and_resent():
    """Keep-alive bytes defeat httpx's read timeout; the deadline must not."""
    inner = _Inner([(100, 0.02), (1, 0.01)])  # 1st: ~2 s of trickle; 2nd: fast
    async with httpx.AsyncClient(
        transport=dl.DeadlineTransport(inner, 0.2, 1), timeout=0.1,
    ) as c:
        t0 = time.monotonic()
        r = await c.post("http://llm/v1/chat/completions", json={})
    assert r.json() == {"ok": True}
    assert time.monotonic() - t0 < 1.0
    assert inner.calls == 2
    assert dl.deadline_hits() == 1


async def test_async_gives_up_after_retries():
    inner = _Inner([(100, 0.02)])
    async with httpx.AsyncClient(transport=dl.DeadlineTransport(inner, 0.1, 1)) as c:
        with pytest.raises(dl.LLMCallDeadlineExceeded):
            await c.post("http://llm/v1/chat/completions", json={})
    assert inner.calls == 2
    assert dl.deadline_hits() == 2


def test_sync_trickling_call_is_cut_and_resent():
    inner = _Inner([(100, 0.02), (1, 0.01)])
    with httpx.Client(transport=dl.DeadlineTransport(inner, 0.2, 1), timeout=0.1) as c:
        t0 = time.monotonic()
        r = c.post("http://llm/v1/chat/completions", json={})
    assert r.json() == {"ok": True}
    assert time.monotonic() - t0 < 1.0
    assert inner.calls == 2
    assert dl.deadline_hits() == 1


def test_sync_gives_up_after_retries():
    inner = _Inner([(100, 0.02)])
    with httpx.Client(transport=dl.DeadlineTransport(inner, 0.1, 0)) as c:
        with pytest.raises(dl.LLMCallDeadlineExceeded):
            c.post("http://llm/v1/chat/completions", json={})
    assert inner.calls == 1


def test_clients_built_from_config():
    cfg = SimpleNamespace(call_deadline_seconds=180.0, deadline_retries=1)
    assert isinstance(dl.deadline_http_client(cfg)._transport, dl.DeadlineTransport)
    assert isinstance(dl.deadline_async_http_client(cfg)._transport, dl.DeadlineTransport)


async def test_agen_retries_a_hung_call_then_yields():
    calls = {"n": 0}

    async def make():
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(5)
        yield "response"

    out = [x async for x in dl.deadline_agen(make, 0.1, 1)]
    assert out == ["response"]
    assert calls["n"] == 2
    assert dl.deadline_hits() == 1


async def test_agen_gives_up_after_retries():
    async def make():
        await asyncio.sleep(5)
        yield "never"

    with pytest.raises(dl.LLMCallDeadlineExceeded):
        _ = [x async for x in dl.deadline_agen(make, 0.05, 1)]
    assert dl.deadline_hits() == 2


def test_hits_reported_in_framework_metrics():
    from desmet.adapters._shared.tracing import compute_framework_metrics
    from desmet.harness.trace import AgentTrace

    # Always present: 0 is distinct from pre-deadline data (key absent).
    assert compute_framework_metrics(AgentTrace(), 10)["llm_deadline_hits"] == 0.0
    dl._note_hit(180.0, 0, 1)
    assert compute_framework_metrics(AgentTrace(), 10)["llm_deadline_hits"] == 1.0


def test_llm_config_defaults():
    from desmet.llm_config import get_config

    cfg = get_config(model="z-ai/glm-5.3")
    assert cfg.call_deadline_seconds == 180.0
    assert cfg.deadline_retries == 1


# ── Every code adapter's real model client is on the deadline ──────────────


def _cfg():
    from desmet.llm_config import LLMConfig, Provider

    return LLMConfig(
        model="z-ai/glm-5.3", temperature=0.0, provider=Provider.OPENROUTER,
        api_key="test", base_url="https://openrouter.ai/api/v1",
    )


def _is_deadline(http_client) -> bool:
    return isinstance(getattr(http_client, "_transport", None), dl.DeadlineTransport)


def test_langgraph_chat_model_uses_deadline_clients():
    pytest.importorskip("langchain_openai")
    from desmet.adapters.multiagent.langgraph import LangGraphAdapter

    llm = LangGraphAdapter._create_chat_model(_cfg())
    assert _is_deadline(llm.root_client._client)
    assert _is_deadline(llm.root_async_client._client)


def test_crewai_llm_uses_deadline_clients(monkeypatch):
    pytest.importorskip("crewai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    from desmet.adapters.multiagent.crewai import CrewAIAdapter
    from desmet.harness.context import StageContext
    from desmet.harness.story import DifficultyLevel, UserStory

    story = UserStory(
        id="US-001", title="t", description="d",
        difficulty=DifficultyLevel.BASIC, category="smoke", prompt="p",
    )
    ctx = StageContext(story=story, workspace=".", platform_id="crewai", model="z-ai/glm-5.3")
    llm = CrewAIAdapter()._create_llm(ctx)
    assert _is_deadline(llm._client._client)
    assert _is_deadline(llm._async_client._client)


def test_agent_framework_client_uses_deadline():
    pytest.importorskip("agent_framework")
    from desmet.adapters.multiagent.agent_framework import AgentFrameworkAdapter

    client = AgentFrameworkAdapter._create_client(_cfg())
    assert _is_deadline(client.client._client)


def test_openai_agents_model_uses_deadline():
    pytest.importorskip("agents")
    from desmet.adapters.sdk.openai_agents import OpenAIAgentsAdapter

    model = OpenAIAgentsAdapter._create_model(_cfg())
    assert _is_deadline(model._client._client)


async def test_google_adk_litellm_calls_run_under_deadline(monkeypatch):
    pytest.importorskip("google.adk.models.lite_llm")
    from google.adk.models.lite_llm import LiteLlm

    from desmet.adapters.sdk.google_adk import GoogleADKAdapter

    calls = {"n": 0}

    async def hung_then_ok(self, llm_request, stream=False):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(5)
        yield "response"

    monkeypatch.setattr(LiteLlm, "generate_content_async", hung_then_ok)
    model = GoogleADKAdapter()._resolve_model_id(_cfg())
    assert isinstance(model, LiteLlm)
    model._desmet_deadline = (0.1, 1)
    out = [r async for r in model.generate_content_async(None)]
    assert out == ["response"]
    assert calls["n"] == 2
