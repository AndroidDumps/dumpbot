"""What a job's progress message says when the job stops early."""

import asyncio
from unittest.mock import AsyncMock, Mock

import fakeredis.aioredis
import pytest

from dumpyarabot import arq_config, arq_jobs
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


def _stub_requester(monkeypatch, name):
    """Stub the Redis lookup of who asked for the cancellation."""
    monkeypatch.setattr(
        arq_config.arq_pool, "get_job_cancel_requester", AsyncMock(return_value=name)
    )


async def test_aborted_job_marks_its_message_and_reraises(monkeypatch):
    """ARQ's clean abort cancels the job task. CancelledError is a
    BaseException, thus the `except Exception` handler of the job never saw
    it and the progress message stayed at its last step for all time."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    # The first checkpoint passes; the abort sets the flag before it cancels.
    monkeypatch.setattr(
        arq_config.arq_pool, "is_job_cancel_requested", AsyncMock(side_effect=[False, True])
    )
    _stub_requester(monkeypatch, None)
    # Stand in for a cancel that lands inside the dump.
    monkeypatch.setattr(
        arq_jobs, "FirmwareDownloader", Mock(side_effect=asyncio.CancelledError)
    )

    job_data = {
        "job_id": "0bf549f22360d904",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
    }

    with pytest.raises(asyncio.CancelledError):
        await arq_jobs.process_firmware_dump({"job_id": "0bf549f22360d904"}, job_data)

    assert job_data["metadata"]["status"] == "cancelled"
    assert "Firmware Dump Cancelled" in queue.send_status_update.await_args.kwargs["text"]


async def test_failure_text_replaces_a_higher_download_progress(redis_client, monkeypatch):
    """The last progress_history step was 15% (download start), but the aria2
    callback stored "40%" texts since. The failure text must still win."""
    queue = MessageQueue()
    queue._redis = redis_client
    queue.send_status_update = AsyncMock()
    queue.send_document = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)

    await queue.store_latest_status_text("job1", "Downloading 40%", sequence=29.0)

    job_data = {
        "job_id": "job1",
        "worker_id": "arq@job1",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
        "metadata": {
            "start_time": "2026-01-01T00:00:00+00:00",
            "progress_history": [{"message": " Downloading firmware...", "percentage": 15.0}],
            "error_context": {"message": "boom", "current_step": " Downloading firmware..."},
        },
    }
    await arq_jobs._send_failure_notification(job_data, "boom", send_log=False)

    assert "Firmware Dump Failed" in await queue.get_latest_status_text("job1")

    # A progress text still in flight cannot bring the download back.
    await queue.store_latest_status_text("job1", "Downloading 45%", sequence=30.75)
    assert "Firmware Dump Failed" in await queue.get_latest_status_text("job1")


def _job_for_cancel_path():
    return {
        "job_id": "0bf549f22360d904",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
    }


async def test_job_timeout_renders_timed_out_not_cancelled(monkeypatch):
    """arq's job_timeout cancels the task like an abort does. With no cancel
    flag and the time limit reached, the message must say "Timed out"."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    monkeypatch.setattr(
        arq_config.arq_pool, "is_job_cancel_requested", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(arq_config.WorkerSettings, "job_timeout", 0)
    monkeypatch.setattr(
        arq_jobs, "FirmwareDownloader", Mock(side_effect=asyncio.CancelledError)
    )
    job_data = _job_for_cancel_path()

    with pytest.raises(asyncio.CancelledError):
        await arq_jobs.process_firmware_dump({"job_id": job_data["job_id"]}, job_data)

    assert job_data["metadata"]["status"] == "failed"
    text = queue.send_status_update.await_args.kwargs["text"]
    assert "Firmware Dump Timed Out" in text
    assert "Cancelled" not in text
    assert queue.store_latest_status_text.await_args.kwargs["sequence"] == arq_jobs._TERMINAL_STATUS_SEQUENCE


async def test_worker_shutdown_posts_no_terminal_state(monkeypatch):
    """A SIGTERM cancels the task and arq runs the job again. A "Cancelled"
    text (terminal sequence) would hide every progress text of the retry."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    monkeypatch.setattr(
        arq_config.arq_pool, "is_job_cancel_requested", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        arq_jobs, "FirmwareDownloader", Mock(side_effect=asyncio.CancelledError)
    )
    job_data = _job_for_cancel_path()

    with pytest.raises(asyncio.CancelledError):
        await arq_jobs.process_firmware_dump(
            {"job_id": job_data["job_id"], "job_try": 1}, job_data
        )

    queue.send_status_update.assert_not_awaited()
    queue.store_latest_status_text.assert_not_awaited()
