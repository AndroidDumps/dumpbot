"""What a job's progress message says when the job stops early."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from dumpyarabot import arq_config, arq_jobs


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


def _job_for_cancel_path():
    return {
        "job_id": "0bf549f22360d904",
        "initial_message_id": 777,
        "initial_chat_id": -100500,
        "dump_args": {"url": "https://example.com/fw.zip", "use_privdump": False},
    }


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
