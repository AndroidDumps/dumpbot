#!/usr/bin/env python3
"""
ARQ Worker Script

This script runs ARQ workers to process firmware dump jobs.
Uses ARQ's built-in worker management for improved performance and reliability.

Usage:
    python run_arq_worker.py [worker_name]

Examples:
    python run_arq_worker.py
    python run_arq_worker.py worker_01
"""

import asyncio
import sys
import signal
from typing import Optional

import arq
from rich.console import Console
from telegram import Bot

from dumpyarabot.arq_config import (
    WorkerSettings,
    after_job_end,
    on_job_start,
    on_startup,
    shutdown_arq,
)
from dumpyarabot.config import settings as _settings
from dumpyarabot.message_queue import message_queue
from dumpyarabot.telegram_http import telegram_request

console = Console()

# Exit status after a drain (SIGUSR1 / `systemctl reload`): the unit restarts
# the worker on it without counting it as a failure.
DRAIN_EXIT_CODE = 75

# How long to wait for the poll loop to stop before cancelling it again.
CANCEL_RETRY_S = 1.0


class ARQWorkerManager:
    """Manages ARQ worker lifecycle with graceful shutdown."""

    def __init__(self, worker_name: Optional[str] = None):
        self.worker_name = worker_name or "arq_worker"
        self.worker: Optional[arq.Worker] = None
        self.bot: Optional[Bot] = None
        self.shutdown_event = asyncio.Event()
        self.draining = False
        self.exit_code = 0

    async def start_worker(self):
        """Start the ARQ worker."""
        console.print(f"[green]Starting ARQ worker: {self.worker_name}[/green]")

        try:
            # Create worker with our settings using the correct API
            self.worker = arq.Worker(
                functions=WorkerSettings.get_functions(),
                redis_settings=WorkerSettings.redis_settings,
                max_jobs=WorkerSettings.max_jobs,
                job_timeout=WorkerSettings.job_timeout,
                keep_result=WorkerSettings.keep_result,
                max_tries=WorkerSettings.max_tries,
                health_check_interval=WorkerSettings.health_check_interval,
                allow_abort_jobs=WorkerSettings.allow_abort_jobs,
                queue_name=WorkerSettings.queue_name,
                on_startup=on_startup,
                on_job_start=on_job_start,
                after_job_end=after_job_end,
            )
            # arq's default (job_timeout + 10s) is too short for the teardown
            # of a timed-out dump; see WorkerSettings.in_progress_grace_s.
            self.worker.in_progress_timeout_s = (
                WorkerSettings.job_timeout + WorkerSettings.in_progress_grace_s
            )

            # Set up signal handlers for graceful shutdown
            self._setup_signal_handlers()

            bot_kwargs = {"token": _settings.TELEGRAM_BOT_TOKEN, "request": telegram_request()}
            if _settings.TELEGRAM_API_BASE_URL:
                base = _settings.TELEGRAM_API_BASE_URL.rstrip("/")
                bot_kwargs["base_url"] = f"{base}/bot"
                bot_kwargs["base_file_url"] = f"{base}/file/bot"
            self.bot = Bot(**bot_kwargs)
            await self.bot.initialize()
            message_queue.set_bot(self.bot)

            console.print(f"[blue]Worker {self.worker_name} started and waiting for jobs...[/blue]")

            worker_task = asyncio.create_task(self.worker.async_run())
            shutdown_task = asyncio.create_task(self.shutdown_event.wait())

            done, pending = await asyncio.wait(
                {worker_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if worker_task in done:
                exc = worker_task.exception()
                if exc is not None:
                    raise exc

            if shutdown_task in done and worker_task not in done:
                console.print(f"[yellow]Shutdown event received, stopping worker {self.worker_name}...[/yellow]")
                await self._stop_worker_task(worker_task)

            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        except Exception as e:
            console.print(f"[red]Error starting worker {self.worker_name}: {e}[/red]")
            raise

    async def _stop_worker_task(self, worker_task: asyncio.Task) -> None:
        """Cancel arq's poll loop, again and again until it stops.

        One cancel is not enough on Python 3.10. Before each command redis-py
        polls the socket under ``async_timeout(0)``, which turns a cancel that
        lands in that window into its own TimeoutError. The cancel is lost and
        arq keeps polling, so the worker would never exit.
        """
        self.worker.allow_pick_jobs = False
        while not worker_task.done():
            worker_task.cancel()
            await asyncio.wait({worker_task}, timeout=CANCEL_RETRY_S)
        try:
            await worker_task
        except asyncio.CancelledError:
            pass

    def _setup_signal_handlers(self):
        """Set up signal handlers for graceful shutdown."""
        def signal_handler(signum, frame):
            console.print(f"[yellow]Received signal {signum}, initiating graceful shutdown...[/yellow]")
            self.shutdown_event.set()

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        loop = asyncio.get_running_loop()

        def drain_handler(signum, frame):
            loop.call_soon_threadsafe(self.request_drain)

        signal.signal(signal.SIGUSR1, drain_handler)

    def request_drain(self) -> None:
        """Stop taking new jobs, then exit once the running ones finish.

        Used to reload the code without cancelling an in-flight dump: systemd
        restarts the worker when it exits with ``DRAIN_EXIT_CODE``.
        """
        if self.draining or self.worker is None:
            return
        self.draining = True
        self.worker.allow_pick_jobs = False
        running = sum(not t.done() for t in self.worker.tasks.values())
        console.print(
            f"[yellow]Draining worker {self.worker_name}: no new jobs, "
            f"waiting for {running} running job(s)[/yellow]"
        )
        asyncio.get_running_loop().create_task(self._finish_drain())

    async def _finish_drain(self) -> None:
        """Wait for the running jobs to finish, then trigger shutdown."""
        while any(not t.done() for t in self.worker.tasks.values()):
            await asyncio.sleep(1)
        console.print(f"[yellow]Worker {self.worker_name} drained, exiting for reload[/yellow]")
        self.exit_code = DRAIN_EXIT_CODE
        self.shutdown_event.set()

    async def shutdown(self):
        """Gracefully shutdown the worker."""
        console.print(f"[yellow]Shutting down worker {self.worker_name}...[/yellow]")

        if self.worker:
            await self.worker.close()

        if self.bot:
            try:
                await self.bot.shutdown()
            except Exception:
                pass

        await shutdown_arq()
        console.print(f"[green]Worker {self.worker_name} shutdown complete[/green]")


async def main():
    """Main entry point for ARQ worker."""
    worker_name = sys.argv[1] if len(sys.argv) > 1 else None

    manager = ARQWorkerManager(worker_name)

    try:
        await manager.start_worker()
    except KeyboardInterrupt:
        console.print("[yellow]Keyboard interrupt received[/yellow]")
    except Exception as e:
        console.print(f"[red]Worker crashed: {e}[/red]")
        sys.exit(1)
    finally:
        await manager.shutdown()

    if manager.exit_code:
        sys.exit(manager.exit_code)


if __name__ == "__main__":
    # Show startup banner
    console.print("\n[bold blue] ARQ Firmware Dump Worker[/bold blue]")
    console.print("[dim]Processing firmware dumps with ARQ queue system[/dim]\n")

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        console.print("\n[yellow]Worker stopped by user[/yellow]")
    except Exception as e:
        console.print(f"\n[red]Fatal error: {e}[/red]")
        sys.exit(1)
