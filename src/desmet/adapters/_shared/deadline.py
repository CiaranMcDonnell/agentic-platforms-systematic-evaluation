"""Hard total-time deadline for a single LLM call, the same on every platform.

The SDK ``timeout`` (``llm_config.DEFAULT_LLM_TIMEOUT``) is httpx's
*gap-between-bytes* timeout. OpenRouter keeps slow requests alive by
trickling whitespace, so that timeout never fires: smoke run 00aaa365
(2026-11-05) had a GLM-5.3 call still open after 295 s, which used up the
whole stage cap.

``DeadlineTransport`` wraps the httpx transport of an OpenAI-SDK client
(LangGraph, CrewAI, MAF, OpenAI Agents). It reads the full response inside
the deadline; a call that runs past it is abandoned and re-sent up to
``retries`` times, then raises ``LLMCallDeadlineExceeded`` (an
``httpx.ReadTimeout``, which the OpenAI SDK reports as ``APITimeoutError``).
Google ADK goes through LiteLLM rather than an OpenAI client, so
``deadline_agen`` applies the same rule around its model call.

Responses are buffered, so a streamed response reaches the caller in one
piece once complete. Deadline hits are counted per process (one container
process runs one stage) and reported as ``llm_deadline_hits``. An abandoned
call may still be billed by the provider; its tokens are never reported to
us, so its cost is unknown.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

_log = logging.getLogger(__name__)

_hits = 0


def deadline_hits() -> int:
    """LLM calls abandoned at the deadline in this process so far."""
    return _hits


def reset_deadline_hits() -> None:
    global _hits
    _hits = 0


def _note_hit(deadline: float, attempt: int, retries: int) -> None:
    global _hits
    _hits += 1
    action = "re-sending" if attempt < retries else "giving up"
    msg = f"LLM call exceeded {deadline:.0f}s deadline (attempt {attempt + 1}/{retries + 1}); {action}"
    _log.warning(msg)
    # stderr is the container's progress channel: make hits visible live.
    print(f"    [llm] {msg}", file=sys.stderr, flush=True)


class LLMCallDeadlineExceeded(httpx.ReadTimeout):
    """An LLM call ran past its total-time deadline on every attempt."""


class _DeadlineHit(Exception):
    pass


def _rebuild(response: httpx.Response, body: bytes) -> httpx.Response:
    # Raw (still content-encoded) bytes with the original headers: the
    # client decodes them exactly as it would have the live stream.
    return httpx.Response(
        status_code=response.status_code,
        headers=response.headers,
        stream=httpx.ByteStream(body),
        extensions=response.extensions,
    )


class DeadlineTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """httpx transport that caps each request's total time.

    Wraps a sync or an async transport; use the matching client type.
    """

    def __init__(self, inner: Any, deadline_seconds: float, retries: int = 1) -> None:
        self._inner = inner
        self._deadline = float(deadline_seconds)
        self._retries = max(0, int(retries))

    # ── async ─────────────────────────────────────────────────────────

    async def _once_async(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        try:
            chunks = [chunk async for chunk in response.stream]
        finally:
            await response.aclose()
        return _rebuild(response, b"".join(chunks))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(self._retries + 1):
            try:
                return await asyncio.wait_for(self._once_async(request), self._deadline)
            except asyncio.TimeoutError:
                _note_hit(self._deadline, attempt, self._retries)
        raise LLMCallDeadlineExceeded(
            f"LLM call exceeded {self._deadline:.0f}s on {self._retries + 1} attempt(s)",
            request=request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()

    # ── sync ──────────────────────────────────────────────────────────

    def _once_sync(self, request: httpx.Request, t0: float) -> httpx.Response:
        # No portable way to cancel a blocking read, so the deadline is
        # checked as bytes arrive (the trickled keep-alive bytes are what
        # defeat the read timeout); a fully silent connection is still
        # bounded by the read timeout.
        response = self._inner.handle_request(request)
        try:
            chunks = []
            for chunk in response.stream:
                chunks.append(chunk)
                if time.monotonic() - t0 > self._deadline:
                    raise _DeadlineHit
        finally:
            response.close()
        return _rebuild(response, b"".join(chunks))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(self._retries + 1):
            try:
                return self._once_sync(request, time.monotonic())
            except _DeadlineHit:
                _note_hit(self._deadline, attempt, self._retries)
        raise LLMCallDeadlineExceeded(
            f"LLM call exceeded {self._deadline:.0f}s on {self._retries + 1} attempt(s)",
            request=request,
        )

    def close(self) -> None:
        self._inner.close()


def deadline_http_client(cfg: Any) -> httpx.Client:
    """Sync httpx client for an OpenAI SDK ``OpenAI(http_client=...)``."""
    return httpx.Client(
        transport=DeadlineTransport(
            httpx.HTTPTransport(), cfg.call_deadline_seconds, cfg.deadline_retries,
        ),
        follow_redirects=True,
    )


def deadline_async_http_client(cfg: Any) -> httpx.AsyncClient:
    """Async httpx client for an OpenAI SDK ``AsyncOpenAI(http_client=...)``."""
    return httpx.AsyncClient(
        transport=DeadlineTransport(
            httpx.AsyncHTTPTransport(), cfg.call_deadline_seconds, cfg.deadline_retries,
        ),
        follow_redirects=True,
    )


async def deadline_agen(
    make: Callable[[], AsyncIterator[Any]],
    deadline_seconds: float,
    retries: int = 1,
) -> AsyncIterator[Any]:
    """Re-yield ``make()``'s items under a total-time deadline per call.

    An attempt that has not finished within the deadline is abandoned and
    re-made (only if it has yielded nothing yet), up to *retries* times;
    then ``LLMCallDeadlineExceeded`` is raised.
    """
    for attempt in range(retries + 1):
        agen = make()
        t0 = time.monotonic()
        yielded = False
        try:
            while True:
                remaining = deadline_seconds - (time.monotonic() - t0)
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    item = await asyncio.wait_for(agen.__anext__(), remaining)
                except StopAsyncIteration:
                    return
                yielded = True
                yield item
        except asyncio.TimeoutError:
            _note_hit(deadline_seconds, attempt, retries)
            if yielded:
                break
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 — best-effort cleanup of an abandoned call
                    pass
    raise LLMCallDeadlineExceeded(
        f"LLM call exceeded {deadline_seconds:.0f}s on {retries + 1} attempt(s)",
        request=httpx.Request("POST", "llm://deadline"),
    )
