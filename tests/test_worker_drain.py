"""Draining a worker for a code reload (SIGUSR1 / `systemctl reload`)."""

import asyncio
from types import SimpleNamespace

from run_arq_worker import ARQWorkerManager


def _manager_with_tasks(*tasks):
    """Build a manager whose worker is running the given tasks.

    Args:
        *tasks: asyncio tasks standing in for running jobs.

    Returns:
        An ARQWorkerManager with a minimal worker attached.
    """
    manager = ARQWorkerManager("test_worker")
    manager.worker = SimpleNamespace(
        allow_pick_jobs=True, tasks={f"job{i}": t for i, t in enumerate(tasks)}
    )
    return manager


async def test_stop_cancels_again_when_the_first_cancel_is_lost(monkeypatch):
    """redis-py can swallow a cancel on Python 3.10; the worker must still stop."""
    monkeypatch.setattr("run_arq_worker.CANCEL_RETRY_S", 0.01)
    manager = _manager_with_tasks()
    cancels = 0

    async def poll_loop():
        nonlocal cancels
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancels += 1
                if cancels > 1:
                    raise

    task = asyncio.create_task(poll_loop())
    await asyncio.sleep(0)

    await asyncio.wait_for(manager._stop_worker_task(task), timeout=2)

    assert cancels == 2
    assert task.cancelled()
    assert manager.worker.allow_pick_jobs is False
