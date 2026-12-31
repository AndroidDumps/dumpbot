"""A request must not be lost or queued twice when Telegram or Redis misbehaves."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from dumpyarabot.message_queue import MessageQueue


@pytest.fixture
async def redis_client():
    """A clean fakeredis instance that decodes to str, like production."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


def _make_queue(redis_client):
    queue = MessageQueue()
    queue._redis = redis_client
    queue._bot = AsyncMock()
    return queue


async def test_verify_creates_message_when_missing_and_stores_ref(redis_client):
    queue = _make_queue(redis_client)
    queue._bot.send_message.return_value = SimpleNamespace(message_id=777)

    job_data = {
        "job_id": "job1",
        "initial_message_id": None,
        "initial_chat_id": None,
        "metadata": {"telegram_context": {"chat_id": -100500}},
        "_queued_text": "Queued...",
        "dump_args": {"initial_message_id": None},
    }

    await queue.verify_telegram_context(job_data)

    # It made a new message and did not edit.
    queue._bot.send_message.assert_awaited_once()
    queue._bot.edit_message_text.assert_not_awaited()
    # It backfilled the job data.
    assert job_data["initial_message_id"] == 777
    assert job_data["initial_chat_id"] == -100500
    assert job_data["metadata"]["telegram_context"]["message_id"] == 777
    # It stored the location for a later retry.
    assert await queue.get_status_message_ref("job1") == (-100500, 777)


# --------------------------------------------------------------------------
# Moderated accept: one review, one job
# --------------------------------------------------------------------------


def _review(request_id="abcd1234"):
    from dumpyarabot.schemas import PendingReview

    return PendingReview(
        request_id=request_id,
        original_chat_id=-1001,
        original_message_id=11,
        requester_id=5,
        requester_username="someone",
        url="https://example.com/fw.zip",
        review_chat_id=-1002,
        review_message_id=22,
    )


@pytest.fixture
async def review_storage(redis_client, monkeypatch):
    from dumpyarabot import redis_storage, storage
    from dumpyarabot.arq_config import arq_pool

    monkeypatch.setattr(redis_storage.RedisStorage, "_redis_client", redis_client)
    monkeypatch.setattr(storage, "USE_REDIS", True)
    monkeypatch.setattr(arq_pool, "find_active_job_for_url", AsyncMock(return_value=None))
    return storage.ReviewStorage


async def test_claim_pending_review_only_succeeds_once(review_storage):
    await review_storage.store_pending_review(None, _review())

    first = await review_storage.claim_pending_review(None, "abcd1234")
    second = await review_storage.claim_pending_review(None, "abcd1234")

    assert first is not None and first.url == "https://example.com/fw.zip"
    assert second is None


async def test_failed_enqueue_gives_the_review_back(review_storage, monkeypatch):
    from dumpyarabot import moderated_handlers
    from dumpyarabot.config import CALLBACK_SUBMIT_ACCEPTANCE

    await review_storage.store_pending_review(None, _review())
    queue = AsyncMock()
    queue.queue_dump_job_with_metadata = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr(moderated_handlers, "message_queue", queue)
    monkeypatch.setattr(
        moderated_handlers, "_create_status_message", AsyncMock(return_value=(1, -1003, "queued"))
    )

    await moderated_handlers._handle_submit_callback(
        AsyncMock(), SimpleNamespace(bot_data={}), f"{CALLBACK_SUBMIT_ACCEPTANCE}abcd1234"
    )

    assert await review_storage.get_pending_review(None, "abcd1234") is not None


async def test_find_active_job_for_url_matches_queued_and_running_jobs(fake_redis, monkeypatch):
    import time

    import arq.jobs
    from arq.constants import in_progress_key_prefix, job_key_prefix

    from dumpyarabot import arq_config, schemas

    pool = arq_config.ARQPool()
    monkeypatch.setattr(pool, "get_pool", AsyncMock(return_value=fake_redis))
    now = int(time.time() * 1000)
    for job_id, url in (("queued", "https://example.com/a.zip"), ("running", "https://EXAMPLE.com/b.zip")):
        payload = {"job_id": job_id, "dump_args": {"url": schemas.AnyHttpUrl(url)}}
        blob = arq.jobs.serialize_job("process_firmware_dump", (payload,), {}, 1, now)
        await fake_redis.set(f"{job_key_prefix}{job_id}", blob)
    await fake_redis.zadd(arq_config.WorkerSettings.queue_name, {"queued": now})
    await fake_redis.set(f"{in_progress_key_prefix}running", b"1")

    assert await pool.find_active_job_for_url("https://example.com/a.zip") == "queued"
    assert await pool.find_active_job_for_url("https://example.com/b.zip") == "running"
    assert await pool.find_active_job_for_url("https://example.com/c.zip") is None
