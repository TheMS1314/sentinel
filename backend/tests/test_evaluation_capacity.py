"""Bound active work independently of client cancellation or request timing."""

import asyncio
import pytest
from fastapi import HTTPException
from app.api import main
from app.core.payment_timing import capture


def test_timeout_and_disconnect_do_not_admit_a_second_payment(monkeypatch):
    async def check():
        slots = asyncio.BoundedSemaphore(1)
        running = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def worker(fn, body, actor):
            calls.append(body)
            running.set()
            await release.wait()
            return body

        monkeypatch.setattr(main, "run_in_threadpool", worker)
        first = asyncio.create_task(main._run_evaluation(slots, "first", "a"))
        await asyncio.wait_for(running.wait(), 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert slots.locked()
        with capture() as times, pytest.raises(HTTPException) as rejected:
            await main._run_evaluation(slots, "second", "a", timeout=0.01)
        assert rejected.value.status_code == 503 and times["evaluation_wait"] > 0
        assert calls == ["first"]
        release.set()
        assert await main._run_evaluation(slots, "third", "a") == "third"
        assert not slots.locked()

    asyncio.run(check())


def test_worker_error_releases_slot_and_preserves_error(monkeypatch):
    def fail(*args):
        raise ValueError("policy error")

    async def check():
        monkeypatch.setattr(main, "_evaluate_http", fail)
        slots = asyncio.BoundedSemaphore(1)
        with pytest.raises(ValueError, match="policy error"):
            await main._run_evaluation(slots, None, None)
        assert not slots.locked()

    asyncio.run(check())
