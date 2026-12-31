
import pytest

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
