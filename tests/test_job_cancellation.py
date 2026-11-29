"""Tests for the terminal state of a cancelled job's progress message.

A cancel must leave the progress message in a cancelled state. Two things can
undo that:

1. A progress update that the worker sent before it saw the cancel, and that
   the consumer sends to Telegram after the cancelled edit.
2. The consumer reads the stored status text of the job before every edit, thus
   a stale text in Redis comes back even when the queued edit is discarded.

The cancelled status text uses a sequence above the 0-100 progress range, thus
Redis keeps it and every later edit renders it.
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import fakeredis.aioredis
import pytest

from dumpyarabot import arq_config, arq_jobs
from dumpyarabot.message_queue import MessageQueue


DOWNLOADING = {
    "current_step": " Downloading firmware...",
    "total_steps": 25,
    "current_step_number": 4,
    "percentage": 16.0,
}
CANCELLED = {
    "current_step": "Cancelled",
    "total_steps": 25,
    "current_step_number": 4,
    "percentage": 16.0,
}


@pytest.fixture
async def redis_client():
    """A clean fakeredis instance that decodes to str, like production."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


def test_cancelled_status_outranks_every_progress_percentage():
    assert arq_jobs._status_update_sequence(CANCELLED) > 100.0
    assert arq_jobs._status_update_sequence({"percentage": 99.0}) == 99.0


async def test_in_flight_progress_cannot_replace_cancelled_text(redis_client):
    queue = MessageQueue()
    queue._redis = redis_client

    await queue.store_latest_status_text(
        "job1", "cancelled text", sequence=arq_jobs._status_update_sequence(CANCELLED)
    )
    # An update the worker sent before it saw the cancel arrives afterwards.
    await queue.store_latest_status_text(
        "job1", "16% downloading", sequence=arq_jobs._status_update_sequence(DOWNLOADING)
    )

    assert await queue.get_latest_status_text("job1") == "cancelled text"


def _stub_requester(monkeypatch, name):
    """Stub the Redis lookup of who asked for the cancellation."""
    monkeypatch.setattr(
        arq_config.arq_pool, "get_job_cancel_requester", AsyncMock(return_value=name)
    )


async def test_cancelled_notification_edits_the_progress_message(monkeypatch):
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    _stub_requester(monkeypatch, None)

    job_data = {
        "job_id": "0bf549f22360d904",
        "worker_id": "arq@0bf549f2",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
        "metadata": {
            "start_time": "2026-01-01T00:00:00+00:00",
            "progress_history": [{"message": " Downloading firmware...", "percentage": 16.0}],
        },
    }

    await arq_jobs._send_cancelled_notification(job_data)

    text = queue.send_status_update.await_args.kwargs["text"]
    assert "Firmware Dump Cancelled" in text
    assert "Cancelled at:  Downloading firmware..." in text
    assert queue.send_status_update.await_args.kwargs["edit_message_id"] == 777
    assert queue.send_status_update.await_args.kwargs["chat_id"] == -100500
    # The stored text must win over any progress text still in flight.
    assert queue.store_latest_status_text.await_args.kwargs["sequence"] > 100.0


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


async def test_cancelled_message_names_who_asked(monkeypatch):
    """The message has to say who stopped the job, not just that it stopped."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    _stub_requester(monkeypatch, "@some_user")

    job_data = {
        "job_id": "0bf549f22360d904",
        "worker_id": "arq@0bf549f2",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
        "metadata": {
            "start_time": "2026-01-01T00:00:00+00:00",
            "progress_history": [{"message": " Downloading firmware...", "percentage": 16.0}],
        },
    }

    await arq_jobs._send_cancelled_notification(job_data)

    text = queue.send_status_update.await_args.kwargs["text"]
    # Underscores are escaped, otherwise the Markdown edit is rejected.
    assert "as requested by @some\\_user" in text


async def test_cancellation_notice_survives_a_requester_lookup_failure(monkeypatch):
    """Losing the name must not cost us the cancellation notice itself."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    monkeypatch.setattr(
        arq_config.arq_pool,
        "get_job_cancel_requester",
        AsyncMock(side_effect=ConnectionError("redis down")),
    )

    job_data = {
        "job_id": "0bf549f22360d904",
        "worker_id": "arq@0bf549f2",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
        "metadata": {
            "start_time": "2026-01-01T00:00:00+00:00",
            "progress_history": [{"message": " Downloading firmware...", "percentage": 16.0}],
        },
    }

    await arq_jobs._send_cancelled_notification(job_data)

    text = queue.send_status_update.await_args.kwargs["text"]
    assert "Firmware Dump Cancelled" in text
    assert "as requested by" not in text


def test_every_terminal_status_outranks_every_progress_percentage():
    """Failed and the 100% success step must beat any in-flight progress
    text, including an aria2 download percentage above the last recorded
    progress_history step."""
    terminal = arq_jobs._TERMINAL_STATUS_SEQUENCE
    assert arq_jobs._status_update_sequence({"current_step": "Failed", "percentage": 15.0}) == terminal
    assert arq_jobs._status_update_sequence({"current_step": "Done", "percentage": 100.0}) == terminal
    # Progress is clamped below the terminal range.
    assert arq_jobs._status_update_sequence({"percentage": 140.0}) == terminal
    assert arq_jobs._status_update_sequence({"percentage": 49.5}) == 49.5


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


async def test_worker_shutdown_on_last_try_renders_failure(monkeypatch):
    """On the last try arq will not run the job again, so say so."""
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
            {"job_id": job_data["job_id"], "job_try": arq_config.WorkerSettings.max_tries},
            job_data,
        )

    assert "Firmware Dump Failed" in queue.send_status_update.await_args.kwargs["text"]


async def test_retry_resets_the_stored_status_text(redis_client, monkeypatch):
    """The interrupted try left a high-sequence text. The retry must start
    from a clean slate, or its progress text is rejected."""
    queue = MessageQueue()
    queue._redis = redis_client
    await queue.store_latest_status_text(
        "0bf549f22360d904", "old Cancelled text", sequence=arq_jobs._TERMINAL_STATUS_SEQUENCE
    )
    queue.verify_telegram_context = AsyncMock()
    queue.send_status_update = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    monkeypatch.setattr(
        arq_config.arq_pool, "is_job_cancel_requested", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(arq_jobs, "_validate_repo_root", Mock(side_effect=RuntimeError("stop here")))
    monkeypatch.setattr(arq_jobs, "_send_failure_notification", AsyncMock())
    for name in ("FirmwareDownloader", "FirmwareExtractor", "PropertyExtractor", "RepoManager"):
        monkeypatch.setattr(arq_jobs, name, Mock())

    job_data = _job_for_cancel_path()
    await arq_jobs.process_firmware_dump({"job_id": job_data["job_id"], "job_try": 2}, job_data)

    latest = await queue.get_latest_status_text(job_data["job_id"])
    assert latest is not None and "old Cancelled text" not in latest
    assert "Firmware Dump in Progress" in latest


async def test_dequeued_notice_is_terminal(monkeypatch):
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)

    await arq_jobs._send_dequeued_notification(_job_for_cancel_path(), "@some_user")

    text = queue.send_status_update.await_args.kwargs["text"]
    assert "Firmware Dump Cancelled" in text
    assert "Removed from the queue by @some\\_user" in text
    assert queue.store_latest_status_text.await_args.kwargs["sequence"] == arq_jobs._TERMINAL_STATUS_SEQUENCE


async def test_work_dir_is_removed_off_the_event_loop(tmp_path, monkeypatch):
    """The multi-GB rmtree runs in a thread, even when the job is cancelled."""
    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(arq_jobs.asyncio, "to_thread", spy_to_thread)

    with pytest.raises(asyncio.CancelledError):
        async with arq_jobs._job_work_dir("dump_abc_", str(tmp_path)) as work_dir:
            (Path(work_dir) / "big.img").write_bytes(b"x")
            raise asyncio.CancelledError

    assert list(tmp_path.iterdir()) == []
    assert len(to_thread_calls) == 1


def test_in_progress_ttl_leaves_room_for_teardown_but_not_past_owner_record():
    grace = arq_config.WorkerSettings.in_progress_grace_s
    # The running_job key uses job_timeout + 300.
    assert 60 <= grace < 300


async def test_run_to_completion_absorbs_a_cancel_of_the_caller():
    from dumpyarabot.process_utils import run_to_completion

    started = asyncio.Event()

    async def step():
        started.set()
        await asyncio.sleep(0.05)
        return "done"

    task = asyncio.create_task(run_to_completion(step()))
    await started.wait()
    task.cancel()

    assert await task == ("done", True)


async def test_cancel_after_publish_still_completes_the_job(monkeypatch):
    """Once the branch is published, neither the cancel flag nor a task
    cancel may turn the job into "Cancelled" or skip the channel post."""
    queue = AsyncMock()
    monkeypatch.setattr(arq_jobs, "message_queue", queue)
    monkeypatch.setattr(
        arq_config.arq_pool, "is_job_cancel_requested", AsyncMock(return_value=True)
    )
    posted = asyncio.Event()
    release = asyncio.Event()

    async def slow_channel_post(*args, **kwargs):
        posted.set()
        await release.wait()

    repo_manager = Mock()
    repo_manager.send_channel_notification = slow_channel_post
    job_data = _job_for_cancel_path()
    job_data["metadata"] = {"progress_history": []}

    from dumpyarabot.process_utils import run_to_completion

    task = asyncio.create_task(run_to_completion(arq_jobs._finish_published_dump(
        job_data, repo_manager, {}, "https://dumps.example.org/x", "dumps/x/y", False
    )))
    await posted.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    result, cancelled = await task
    assert cancelled is True
    assert result["success"] is True
    assert job_data["metadata"]["status"] == "completed"
    assert "Firmware Dump Completed" in queue.send_status_update.await_args.kwargs["text"]
