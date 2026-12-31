"""Tests for the dump flow when the Telegram proxy is slow.

The bot reaches Telegram through a proxy. A slow proxy makes a send time out.
These tests check two behaviours:

1. The first status message send retries after a network timeout. A bad request
   does not retry. It goes up to the caller.
2. The worker makes a status message when the job has none. The worker keeps the
   message location in Redis. A retry or a recovery uses the same message. This
   stops duplicate messages.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from telegram.error import BadRequest, Forbidden, TimedOut

from dumpyarabot import handlers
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


# --------------------------------------------------------------------------
# _send_initial_message_with_retry
# --------------------------------------------------------------------------


async def test_initial_send_success_returns_message(monkeypatch):
    message = SimpleNamespace(message_id=42)
    send = AsyncMock(return_value=message)
    monkeypatch.setattr(handlers.message_queue, "send_immediate_message", send)

    result = await handlers._send_initial_message_with_retry(
        chat_id=-100, text="hi", reply_to_message_id=None
    )

    assert result is message
    assert send.await_count == 1


async def test_initial_send_retries_then_gives_up_on_timeout(monkeypatch):
    monkeypatch.setattr(handlers, "INITIAL_MESSAGE_RETRY_DELAY", 0)
    send = AsyncMock(side_effect=TimedOut())
    monkeypatch.setattr(handlers.message_queue, "send_immediate_message", send)

    result = await handlers._send_initial_message_with_retry(
        chat_id=-100, text="hi", reply_to_message_id=None
    )

    # Every try times out. The function returns None. The caller then queues
    # the job without the message.
    assert result is None
    assert send.await_count == handlers.INITIAL_MESSAGE_SEND_ATTEMPTS


async def test_initial_send_does_not_retry_bad_request(monkeypatch):
    # BadRequest is a NetworkError subclass but it is not transient. It must go
    # up to the caller after one try. It must not become a silent "queue anyway".
    monkeypatch.setattr(handlers, "INITIAL_MESSAGE_RETRY_DELAY", 0)
    send = AsyncMock(side_effect=BadRequest("bad markdown"))
    monkeypatch.setattr(handlers.message_queue, "send_immediate_message", send)

    with pytest.raises(BadRequest):
        await handlers._send_initial_message_with_retry(
            chat_id=-100, text="hi", reply_to_message_id=None
        )
    assert send.await_count == 1


# --------------------------------------------------------------------------
# store / get status message reference
# --------------------------------------------------------------------------


async def test_status_message_ref_round_trip(redis_client):
    queue = _make_queue(redis_client)
    await queue.store_status_message_ref("job1", -100500, 777)
    assert await queue.get_status_message_ref("job1") == (-100500, 777)


async def test_status_message_ref_missing_returns_none(redis_client):
    queue = _make_queue(redis_client)
    assert await queue.get_status_message_ref("nope") is None


# --------------------------------------------------------------------------
# verify_telegram_context
# --------------------------------------------------------------------------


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


async def test_verify_reuses_stored_message_instead_of_creating(redis_client):
    queue = _make_queue(redis_client)
    await queue.store_status_message_ref("job1", -100500, 555)

    job_data = {
        "job_id": "job1",
        "initial_message_id": None,
        "initial_chat_id": None,
        "metadata": {"telegram_context": {"chat_id": -100500}},
        "_queued_text": "Queued...",
        "dump_args": {"initial_message_id": None},
    }

    await queue.verify_telegram_context(job_data)

    # It found the stored message. It edited that message. It did not make a
    # second message.
    queue._bot.send_message.assert_not_awaited()
    queue._bot.edit_message_text.assert_awaited_once()
    assert job_data["initial_message_id"] == 555


async def test_verify_raises_when_bot_is_blocked_on_create(redis_client):
    queue = _make_queue(redis_client)
    queue._bot.send_message.side_effect = Forbidden("bot was blocked by the user")

    job_data = {
        "job_id": "job1",
        "initial_message_id": None,
        "initial_chat_id": None,
        "metadata": {"telegram_context": {"chat_id": -100500}},
        "_queued_text": "Queued...",
        "dump_args": {"initial_message_id": None},
    }

    # A blocked bot is a permanent error. The job must abort before heavy work.
    with pytest.raises(RuntimeError):
        await queue.verify_telegram_context(job_data)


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


async def test_second_submit_after_failed_delete_does_not_queue_again(review_storage, monkeypatch):
    """Telegram cannot delete a review message older than 48h. That used to
    leave the review pending, and a second accept queued the job again."""
    from dumpyarabot import moderated_handlers
    from dumpyarabot.config import CALLBACK_SUBMIT_ACCEPTANCE

    await review_storage.store_pending_review(None, _review())
    queue = AsyncMock()
    queue.queue_dump_job_with_metadata = AsyncMock(return_value="job1")
    monkeypatch.setattr(moderated_handlers, "message_queue", queue)
    monkeypatch.setattr(
        moderated_handlers, "_create_status_message", AsyncMock(return_value=(1, -1003, "queued"))
    )
    query = AsyncMock()
    query.delete_message = AsyncMock(side_effect=BadRequest("Message can't be deleted"))
    context = SimpleNamespace(bot_data={})

    callback_data = f"{CALLBACK_SUBMIT_ACCEPTANCE}abcd1234"
    await moderated_handlers._handle_submit_callback(query, context, callback_data)
    await moderated_handlers._handle_submit_callback(query, context, callback_data)

    queue.queue_dump_job_with_metadata.assert_awaited_once()
    assert await review_storage.get_pending_review(None, "abcd1234") is None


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


async def test_duplicate_url_accept_keeps_the_review_and_queues_nothing(review_storage, monkeypatch):
    from dumpyarabot import moderated_handlers
    from dumpyarabot.arq_config import arq_pool
    from dumpyarabot.config import CALLBACK_SUBMIT_ACCEPTANCE

    await review_storage.store_pending_review(None, _review())
    monkeypatch.setattr(arq_pool, "find_active_job_for_url", AsyncMock(return_value="feedbeef00000000"))
    queue = AsyncMock()
    monkeypatch.setattr(moderated_handlers, "message_queue", queue)
    query = AsyncMock()

    await moderated_handlers._handle_submit_callback(
        query, SimpleNamespace(bot_data={}), f"{CALLBACK_SUBMIT_ACCEPTANCE}abcd1234"
    )

    queue.queue_dump_job_with_metadata.assert_not_awaited()
    assert "feedbeef00000000" in query.edit_message_text.await_args.args[0]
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


async def test_file_output_command_reports_timeout_before_the_process_exists(tmp_path, monkeypatch):
    """A timeout raised while spawning the process must not crash cleanup."""
    import asyncio

    from dumpyarabot import process_utils

    async def _timeout(*args, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _timeout)

    result = await process_utils.run_command_with_file_output(
        "true",
        output_file=tmp_path / "out.txt",
        timeout=1,
        quiet=True,
    )

    assert result.timeout_occurred is True
    assert result.returncode == -1
    assert result.stderr == "Command timed out"
