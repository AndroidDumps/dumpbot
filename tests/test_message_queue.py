import asyncio

import pytest
from telegram.error import NetworkError

from dumpyarabot.message_queue import (
    MessagePriority,
    MessageQueue,
    MessageType,
    QueuedMessage,
)


CHAT_ID = -1001
EDIT_MESSAGE_ID = 42


def _edit_message(sequence=None) -> QueuedMessage:
    return QueuedMessage(
        type=MessageType.STATUS_UPDATE,
        priority=MessagePriority.NORMAL,
        chat_id=CHAT_ID,
        text="Step 20/25",
        edit_message_id=EDIT_MESSAGE_ID,
        edit_sequence=sequence,
        context={"job_id": "job-1"},
    )


@pytest.mark.asyncio
async def test_telegram_operation_has_hard_wall_clock_deadline():
    queue = MessageQueue()

    with pytest.raises(NetworkError, match="hard deadline"):
        await queue._call_telegram(asyncio.sleep(1), timeout=0.001)


# The tests below run the real Lua scripts against an in-process Redis.


def _fake_redis():
    import fakeredis.aioredis

    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.mark.asyncio
async def test_later_edit_supersedes_earlier_failed_edit():
    """Step 21 succeeds, thus the bot must discard the retry of step 20."""
    queue = MessageQueue()
    queue._redis = _fake_redis()

    step20 = _edit_message()
    step21 = _edit_message()
    await queue.publish(step20)
    await queue.publish(step21)
    assert step20.edit_sequence < step21.edit_sequence

    # Step 20 fails and waits for a retry. Step 21 then succeeds.
    await queue._mark_edit_applied(step21)

    # The bot must discard step 20 and must not put it in the queue again.
    assert await queue._is_stale_edit(step20) is True
    queue_key = queue._make_queue_key(step20.priority)
    before = await queue._redis.llen(queue_key)
    await queue._requeue_message(step20)
    assert await queue._redis.llen(queue_key) == before

    # A later edit must continue to operate.
    step22 = _edit_message()
    await queue.publish(step22)
    assert await queue._is_stale_edit(step22) is False


@pytest.mark.asyncio
async def test_counter_restarts_at_watermark_when_redis_loses_the_counter():
    """A lost counter key must not stop all subsequent edits."""
    queue = MessageQueue()
    queue._redis = _fake_redis()

    for _ in range(50):
        message = _edit_message()
        await queue.publish(message)
        await queue._mark_edit_applied(message)

    counter_key = queue._make_edit_sequence_key(CHAT_ID, EDIT_MESSAGE_ID)
    await queue._redis.delete(counter_key)

    # Without the watermark, the counter would start again at 1. The bot would
    # then discard this edit and every edit after it.
    message = _edit_message()
    await queue.publish(message)
    assert message.edit_sequence == 51
    assert await queue._is_stale_edit(message) is False
