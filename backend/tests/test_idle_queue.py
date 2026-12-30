"""Verify the SQL queue coordinates empty polls but not active job claims."""

import asyncio
from unittest.mock import Mock
from app.core.postgres_queue import PostgresEvaluationQueue


def test_idle_workers_share_probe_then_resume_parallel_claims():
    async def check():
        queue = PostgresEvaluationQueue(lambda _: None)
        queue._claim = Mock(return_value=None)
        assert await queue._next_claim() is None
        pending = [asyncio.create_task(queue._next_claim()) for _ in range(4)]
        await asyncio.sleep(0)
        assert queue._poll.locked()
        assert queue._claim.call_count == 1
        queue._claim.return_value = "job"
        queue._enqueue = Mock(return_value=["id"])
        assert await queue.enqueue({}) == "id"
        assert await asyncio.gather(*pending) == ["job"] * 4
        assert not queue._idle and queue._claim.call_count == 5

    asyncio.run(check())


def test_idle_queue_finds_remote_jobs_and_stop_wakes_waiters():
    async def check():
        queue = PostgresEvaluationQueue(lambda _: None)
        queue._claim = Mock(side_effect=[None, "remote", None])
        assert await queue._next_claim() is None
        assert await asyncio.wait_for(queue._next_claim(), 2) == "remote"
        assert await queue._next_claim() is None
        queue._workers = [asyncio.create_task(queue._next_claim()) for _ in range(4)]
        await asyncio.sleep(0)
        await queue.stop()
        assert queue._claim.call_count == 3

    asyncio.run(check())
