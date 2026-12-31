"""Unit tests for ARQ worker crash recovery."""

import json
import subprocess
import time
from unittest.mock import AsyncMock

import arq.jobs
from arq.constants import (
    in_progress_key_prefix,
    job_key_prefix,
    result_key_prefix,
    retry_key_prefix,
)

from dumpyarabot import arq_config
from dumpyarabot.config import settings
from dumpyarabot.schemas import JobCancelResult


async def _seed_orphan(fake_redis, *, job_id: str, payload: dict, queue_name: str,
                       pid: int, start_time: int, boot_id: str):
    """Seed Redis with an in-progress job that looks like a crashed worker
    left behind: arq:in-progress, arq:job, queue ZSET entry, and a
    running_job blob whose owner is not actually alive."""
    job_blob = arq.jobs.serialize_job(
        function_name="process_firmware_dump",
        args=(payload,),
        kwargs={},
        job_try=1,
        enqueue_time_ms=int(time.time() * 1000),
    )
    await fake_redis.set(f"{job_key_prefix}{job_id}", job_blob)
    await fake_redis.set(f"{in_progress_key_prefix}{job_id}", b"1")
    await fake_redis.zadd(queue_name, {job_id: int(time.time() * 1000)})
    running_key = f"{settings.REDIS_KEY_PREFIX}running_job:{job_id}"
    await fake_redis.set(
        running_key,
        json.dumps({
            "worker_id": "arq@dead",
            "pid": pid,
            "start_time": start_time,
            "boot_id": boot_id,
        }),
    )


class TestRecoverCrashedJob:
    async def test_orphan_with_blob_writes_failed_result_and_cleans_keys(self, mocker, fake_redis):
        pool = arq_config.ARQPool()
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))

        # Pretend the recorded owner is on a different boot.
        mocker.patch("dumpyarabot.arq_config._read_boot_id", return_value="BOOT-NEW")

        # Telegram side-effect: stub out so the test stays Redis-only.
        sent = AsyncMock()
        mocker.patch("dumpyarabot.arq_config._send_recovery_notification", sent)

        queue_name = arq_config.WorkerSettings.queue_name
        payload = {
            "job_id": "job-1",
            "initial_message_id": 10,
            "initial_chat_id": -1001,
            "dump_args": {"url": "https://example.com/firmware.zip"},
        }
        await _seed_orphan(
            fake_redis,
            job_id="job-1",
            payload=payload,
            queue_name=queue_name,
            pid=999999,
            start_time=42,
            boot_id="BOOT-OLD",
        )

        recovered = await pool._recover_crashed_job("job-1")

        assert recovered is True
        # ARQ-owned keys: deleted/zrem'd.
        assert await fake_redis.exists(f"{retry_key_prefix}job-1") == 0
        assert await fake_redis.exists(f"{in_progress_key_prefix}job-1") == 0
        assert await fake_redis.exists(f"{job_key_prefix}job-1") == 0
        assert await fake_redis.zscore(queue_name, "job-1") is None
        # Custom keys: deleted.
        assert await fake_redis.exists(f"{settings.REDIS_KEY_PREFIX}running_job:job-1") == 0
        # Result key: written, deserializable, success=False.
        result_bytes = await fake_redis.get(f"{result_key_prefix}job-1")
        assert result_bytes is not None
        result = arq.jobs.deserialize_result(result_bytes)
        assert result.success is False
        assert isinstance(result.result, Exception)
        # Telegram notification: invoked exactly once with the recovered payload.
        sent.assert_awaited_once()
        sent_payload = sent.await_args.args[0]
        assert sent_payload["initial_message_id"] == 10
        assert sent_payload["initial_chat_id"] == -1001
        # Recovery populates metadata.error_context so the formatter actually
        # renders the failure reason (the gate at message_formatting.py:347
        # requires error_context to be truthy, and the worker was SIGKILLed
        # before any except-block could set it on its own).
        err_ctx = sent_payload["metadata"]["error_context"]
        assert err_ctx["current_step"] == "Worker killed (SIGKILL/OOM/crash)"
        assert "Worker process killed" in err_ctx["message"]
        assert err_ctx["traceback"] is None
        assert sent_payload["metadata"]["status"] == "failed"

    async def test_live_owner_keeps_its_job_until_the_pid_is_reused(self, mocker, fake_redis):
        """A starting worker must not fail a job that another worker still runs.

        This process is the owner, so the PID, /proc and boot id are real.
        """
        pool = arq_config.ARQPool()
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        sent = AsyncMock()
        mocker.patch("dumpyarabot.arq_config._send_recovery_notification", sent)
        queue_name = arq_config.WorkerSettings.queue_name
        await _seed_orphan(
            fake_redis,
            job_id="job-2",
            payload={"job_id": "job-2", "initial_message_id": 1, "initial_chat_id": -1, "dump_args": {}},
            queue_name=queue_name,
            pid=999999,
            start_time=42,
            boot_id="BOOT-OLD",
        )
        await pool.register_running_job("job-2", "arq@this-process")

        assert await pool._recover_crashed_job("job-2") is False
        assert await fake_redis.exists(f"{in_progress_key_prefix}job-2") == 1
        assert await fake_redis.zscore(queue_name, "job-2") is not None
        sent.assert_not_awaited()

        # The recorded PID now belongs to another live process: the owner is dead.
        running_key = f"{settings.REDIS_KEY_PREFIX}running_job:job-2"
        owner = json.loads(await fake_redis.get(running_key))
        with subprocess.Popen(["sleep", "60"]) as other:
            await fake_redis.set(running_key, json.dumps({**owner, "pid": other.pid}))
            recovered = await pool._recover_crashed_job("job-2")
            other.kill()

        assert recovered is True
        sent.assert_awaited_once()

    async def test_existing_result_key_short_circuits(self, mocker, fake_redis):
        pool = arq_config.ARQPool()
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        mocker.patch("dumpyarabot.arq_config._read_boot_id", return_value="BOOT-NEW")
        sent = AsyncMock()
        mocker.patch("dumpyarabot.arq_config._send_recovery_notification", sent)

        # Seed a result key directly — recovery should refuse to clobber it.
        await fake_redis.set(f"{result_key_prefix}job-3", b"previously-written")
        queue_name = arq_config.WorkerSettings.queue_name
        await _seed_orphan(
            fake_redis,
            job_id="job-3",
            payload={"job_id": "job-3", "initial_message_id": 1, "initial_chat_id": -1, "dump_args": {}},
            queue_name=queue_name,
            pid=999999,
            start_time=42,
            boot_id="BOOT-OLD",
        )

        recovered = await pool._recover_crashed_job("job-3")

        assert recovered is False
        assert await fake_redis.get(f"{result_key_prefix}job-3") == b"previously-written"
        sent.assert_not_awaited()


class TestOnStartup:


    async def test_in_progress_only_orphan_picked_up_via_in_progress_scan(self, mocker, fake_redis):
        """on_startup must also scan arq:in-progress:* and recover ids with
        no matching running_job. This covers the residual window where a kill
        hits between ARQ setting in-progress (worker.py:465) and on_job_start
        firing (worker.py:584)."""
        pool = arq_config.arq_pool
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        mocker.patch("dumpyarabot.arq_config._send_recovery_notification", AsyncMock())

        queue_name = arq_config.WorkerSettings.queue_name
        payload = {"job_id": "ghost-job", "initial_message_id": 1, "initial_chat_id": -1, "dump_args": {}}
        job_blob = arq.jobs.serialize_job(
            function_name="process_firmware_dump",
            args=(payload,),
            kwargs={},
            job_try=1,
            enqueue_time_ms=int(time.time() * 1000),
        )
        await fake_redis.set(f"{job_key_prefix}ghost-job", job_blob)
        await fake_redis.set(f"{in_progress_key_prefix}ghost-job", b"1")
        await fake_redis.zadd(queue_name, {"ghost-job": int(time.time() * 1000)})
        # Crucially: NO <prefix>running_job:ghost-job key.

        await arq_config.on_startup(ctx={})

        assert await fake_redis.exists(f"{in_progress_key_prefix}ghost-job") == 0
        assert await fake_redis.zscore(queue_name, "ghost-job") is None
        assert await fake_redis.exists(f"{result_key_prefix}ghost-job") == 1


class TestClearQueuedJobs:
    async def test_keeps_in_progress_jobs_and_notifies_removed_ones(self, mocker, fake_redis):
        pool = arq_config.ARQPool()
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        notify = AsyncMock()
        mocker.patch("dumpyarabot.arq_jobs._send_dequeued_notification", notify)
        queue_name = arq_config.WorkerSettings.queue_name
        now = int(time.time() * 1000)

        for job_id in ("running", "waiting"):
            payload = {
                "job_id": job_id,
                "initial_message_id": 10,
                "initial_chat_id": -1001,
                "dump_args": {"url": "https://example.com/firmware.zip"},
            }
            blob = arq.jobs.serialize_job(
                function_name="process_firmware_dump",
                args=(payload,),
                kwargs={},
                job_try=1,
                enqueue_time_ms=now,
            )
            await fake_redis.set(f"{job_key_prefix}{job_id}", blob)
            await fake_redis.set(f"{retry_key_prefix}{job_id}", b"1")
            await fake_redis.zadd(queue_name, {job_id: now})
        await fake_redis.set(f"{in_progress_key_prefix}running", b"1")

        removed = await pool.clear_queued_jobs(requested_by="@admin")

        assert removed == ["waiting"]
        # The running job keeps everything arq needs to finish it.
        assert await fake_redis.zscore(queue_name, "running") is not None
        assert await fake_redis.exists(f"{job_key_prefix}running") == 1
        assert await fake_redis.exists(f"{retry_key_prefix}running") == 1
        # The waiting job is gone.
        assert await fake_redis.zscore(queue_name, "waiting") is None
        assert await fake_redis.exists(f"{job_key_prefix}waiting") == 0
        assert await fake_redis.exists(f"{retry_key_prefix}waiting") == 0
        notify.assert_awaited_once()
        assert notify.await_args.args[0]["job_id"] == "waiting"
        assert notify.await_args.args[1] == "@admin"


class TestSweepStaleWorkDirs:

    async def test_removes_young_orphans_and_keeps_live_jobs(self, mocker, fake_redis, isolated_work_dir_base):
        pool = arq_config.arq_pool
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        base = isolated_work_dir_base

        orphan = base / "dump_aaaa_x_y"          # suffix with "_", no keys
        running = base / "dump_bbbb_zz"          # owned by a live worker
        in_progress = base / "dump_cccc_zz"      # in arq's pre-hook window
        unparsed = base / "dump_notes"           # young, unknown format
        for d in (orphan, running, in_progress, unparsed):
            d.mkdir()
            (d / "f").write_bytes(b"x")
        await fake_redis.set(f"{settings.REDIS_KEY_PREFIX}running_job:bbbb", b"{}")
        await fake_redis.set(f"{in_progress_key_prefix}cccc", b"1")

        await arq_config._sweep_stale_work_dirs()

        assert not orphan.exists()
        assert running.exists()
        assert in_progress.exists()
        assert unparsed.exists()


class TestCancelJob:
    async def _seed_queued(self, fake_redis, job_id):
        payload = {
            "job_id": job_id,
            "initial_message_id": 10,
            "initial_chat_id": -1001,
            "dump_args": {"url": "https://example.com/firmware.zip"},
        }
        blob = arq.jobs.serialize_job(
            function_name="process_firmware_dump",
            args=(payload,),
            kwargs={},
            job_try=1,
            enqueue_time_ms=int(time.time() * 1000),
        )
        await fake_redis.set(f"{job_key_prefix}{job_id}", blob)
        await fake_redis.zadd(arq_config.WorkerSettings.queue_name, {job_id: int(time.time() * 1000)})

    async def test_queued_job_is_removed_without_waiting_for_a_worker(self, mocker, fake_redis):
        pool = arq_config.ARQPool()
        mocker.patch.object(pool, "get_pool", AsyncMock(return_value=fake_redis))
        notify = AsyncMock()
        mocker.patch("dumpyarabot.arq_jobs._send_dequeued_notification", notify)
        abort = mocker.patch("arq.jobs.Job.abort", AsyncMock())
        await self._seed_queued(fake_redis, "a1b2c3d4")

        result = await pool.cancel_job("a1b2c3d4", requested_by="@admin")

        assert result == JobCancelResult.CANCELLED
        abort.assert_not_awaited()
        assert await fake_redis.zscore(arq_config.WorkerSettings.queue_name, "a1b2c3d4") is None
        assert await fake_redis.exists(f"{job_key_prefix}a1b2c3d4") == 0
        assert await fake_redis.exists(f"{settings.REDIS_KEY_PREFIX}cancel_requested:a1b2c3d4") == 0
        notify.assert_awaited_once()
        assert notify.await_args.args[1] == "@admin"
