"""Process utilities for running external commands with standardized error handling."""

import asyncio
import contextvars
import os
import signal
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar, Union

from rich.console import Console

console = Console()
_current_job_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_job_id", default=None)

# Common timeout durations in seconds, for use as `timeout=` arguments.
FIVE_MINUTES = 300.0
HALF_HOUR = 1800.0
ONE_HOUR = 3600.0


_T = TypeVar("_T")


def _record_command_failure(command: List[str], returncode: int, output: str) -> None:
    """Copy the tail of a failed command's output into the worker/job logs.

    quiet commands print nothing, and a long stderr is only printed when it is
    short, so without this a failed 7z/git/aria2c run leaves no trace in /logs.
    """
    from dumpyarabot.worker_logs import record_worker_log_line

    tail = "\n".join(output.strip().splitlines()[-15:])[-1500:]
    if tail:
        record_worker_log_line(f"$ {' '.join(command)} (exit {returncode})\n{tail}")


def absorb_current_task_cancel() -> None:
    """Undo the cancel request of the current task after catching it.

    On Python 3.11+ a task counts its pending cancel requests; one that is
    caught and not re-raised must be uncancelled, or asyncio.timeout() and
    TaskGroup misbehave later in the task. Python 3.10 has no counter.
    """
    task = asyncio.current_task()
    uncancel = getattr(task, "uncancel", None)
    if uncancel is not None:
        uncancel()


async def run_to_completion(aw: Awaitable[_T]) -> Tuple[_T, bool]:
    """Run ``aw`` to its end even if the calling task is cancelled meanwhile.

    For steps that must not stop half-way, e.g. the work after a dump is
    published. A cancel of the caller is absorbed, not re-raised; the caller
    decides what to do with it.

    Args:
        aw: The coroutine or future to run.

    Returns:
        ``(result, cancelled)``: the result of ``aw`` and whether a cancel of
        the caller was absorbed.

    Raises:
        Whatever ``aw`` raises.
    """
    inner = asyncio.ensure_future(aw)
    cancelled = False
    while True:
        try:
            return await asyncio.shield(inner), cancelled
        except asyncio.CancelledError:
            if inner.done():
                # ``aw`` itself was cancelled (or the cancel raced its end).
                if inner.cancelled():
                    raise
                return inner.result(), True
            cancelled = True
            absorb_current_task_cancel()


def _subprocess_spawn_kwargs() -> Dict[str, Any]:
    """Create platform-appropriate subprocess spawn kwargs for isolated process groups."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_process_tree(process: Optional[asyncio.subprocess.Process]) -> None:
    """SIGKILL the subprocess and any descendants in its session/process group.

    Plain process.kill() only signals the immediate child, leaking grandchildren
    (e.g. ssh spawned by git push) on long-running ops.
    """
    if process is None or process.returncode is not None:
        return
    pid = process.pid
    if pid is None:
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, OSError):
        try:
            process.kill()
        except ProcessLookupError:
            pass


def set_current_job_id(job_id: Optional[str]) -> contextvars.Token:
    """Set the current job id for subprocess registration."""
    return _current_job_id.set(job_id)


def reset_current_job_id(token: contextvars.Token) -> None:
    """Restore the previous current job id."""
    _current_job_id.reset(token)


async def _register_process_for_current_job(pid: Optional[int]) -> None:
    """Associate a spawned subprocess PID with the active job, if any."""
    job_id = _current_job_id.get()
    if not job_id or pid is None:
        return

    try:
        from dumpyarabot.arq_config import arq_pool
        await arq_pool.register_job_process(job_id, pid)
    except Exception as e:
        console.print(f"[yellow]Could not register subprocess {pid} for job {job_id}: {e}[/yellow]")


async def _unregister_process_for_current_job(pid: Optional[int]) -> None:
    """Disassociate a subprocess PID from the active job, if any."""
    job_id = _current_job_id.get()
    if not job_id or pid is None:
        return

    try:
        from dumpyarabot.arq_config import arq_pool
        await arq_pool.unregister_job_process(job_id, pid)
    except Exception as e:
        console.print(f"[yellow]Could not unregister subprocess {pid} for job {job_id}: {e}[/yellow]")


class ProcessResult:
    """Result of a process execution."""

    def __init__(
        self,
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        command: List[str] = None,
        timeout_occurred: bool = False,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.command = command or []
        self.timeout_occurred = timeout_occurred

    @property
    def success(self) -> bool:
        """Whether the command succeeded."""
        return self.returncode == 0

    @property
    def command_str(self) -> str:
        """Command as a string for logging."""
        return " ".join(self.command)


async def run_command(
    *args: str,
    cwd: Optional[Union[str, Path]] = None,
    timeout: Optional[float] = None,
    capture_output: bool = True,
    check: bool = False,
    env: Optional[Dict[str, str]] = None,
    description: Optional[str] = None,
    quiet: bool = False,
) -> ProcessResult:
    """
    Run an external command with standardized error handling.

    Args:
        *args: Command and arguments
        cwd: Working directory
        timeout: Command timeout in seconds
        capture_output: Whether to capture stdout/stderr
        check: Whether to raise exception on non-zero exit
        env: Environment variables to add/override
        description: Human-readable description for logging
        quiet: Whether to suppress progress logging

    Returns:
        ProcessResult with command output and status

    Raises:
        ProcessException: If check=True and command fails
    """
    command = list(args)
    log_desc = description or f"Running {command[0]}"

    if not quiet:
        console.print(f"[blue]{log_desc}...[/blue]")

    # Prepare environment
    process_env = os.environ.copy()
    if env:
        process_env.update(env)

    # Prepare stdio redirects
    stdout_redirect = asyncio.subprocess.PIPE if capture_output else asyncio.subprocess.DEVNULL
    stderr_redirect = asyncio.subprocess.PIPE if capture_output else asyncio.subprocess.DEVNULL

    process = None

    try:
        # Create and run process
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(cwd) if cwd else None,
            stdout=stdout_redirect,
            stderr=stderr_redirect,
            env=process_env,
            **_subprocess_spawn_kwargs(),
        )
        await _register_process_for_current_job(process.pid)

        # Wait for completion with timeout
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )

        # Decode output
        stdout = stdout_bytes.decode() if stdout_bytes else ""
        stderr = stderr_bytes.decode() if stderr_bytes else ""

        result = ProcessResult(
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
            command=command,
        )

        if not result.success:
            _record_command_failure(command, result.returncode, stderr or stdout)

        # Log result
        if not quiet:
            if result.success:
                console.print(f"[green]{log_desc} completed successfully[/green]")
            else:
                console.print(f"[red]{log_desc} failed with exit code {result.returncode}[/red]")
                if stderr and len(stderr) < 500:  # Only log short error messages
                    console.print(f"[red]Error: {stderr.strip()}[/red]")

        # Check for errors if requested
        if check and not result.success:
            error_msg = f"Command failed: {result.command_str}"
            if result.stderr:
                error_msg += f" - {result.stderr.strip()}"
            raise ProcessException(error_msg, result)

        return result

    except asyncio.TimeoutError:
        # Kill the whole process tree if it's still running
        if process.returncode is None:
            _kill_process_tree(process)
            await process.wait()

        result = ProcessResult(
            returncode=-1,
            stderr="Command timed out",
            command=command,
            timeout_occurred=True,
        )

        _record_command_failure(command, -1, "timed out")

        if not quiet:
            console.print(f"[red]{log_desc} timed out after {timeout}s[/red]")

        if check:
            error_msg = f"Command timed out after {timeout}s: {result.command_str}"
            raise ProcessException(error_msg, result)

        return result

    except asyncio.CancelledError:
        if process and process.returncode is None:
            _kill_process_tree(process)
            try:
                await process.wait()
            except Exception:
                pass

        if not quiet:
            console.print(f"[yellow]{log_desc} cancelled[/yellow]")
        raise

    except Exception as e:
        if not quiet:
            console.print(f"[red]{log_desc} failed with exception: {e}[/red]")

        if check:
            raise ProcessException(f"Command failed: {command[0]} - {e}")

        # Return failure result
        return ProcessResult(
            returncode=-1,
            stderr=str(e),
            command=command,
        )
    finally:
        if process is not None:
            await _unregister_process_for_current_job(process.pid)


async def run_command_with_input(
    *args: str,
    feed: Callable[[asyncio.StreamWriter], Awaitable[None]],
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
    description: Optional[str] = None,
) -> None:
    """Run a command whose stdin is streamed by ``feed``, failing on a non-zero exit.

    stdout is discarded. On timeout, cancellation or an error in ``feed``,
    the command's whole process tree is killed.

    Args:
        *args: Command and arguments.
        feed: Coroutine function that writes the input to the given stream;
            the stream is closed after it returns.
        env: Environment variables to add or override.
        timeout: Timeout in seconds for the whole run.
        description: Human-readable description for logging.

    Raises:
        ProcessException: If the command exits non-zero or times out.
    """
    command = list(args)
    log_desc = description or f"Running {command[0]}"
    console.print(f"[blue]{log_desc}...[/blue]")
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {})},
        **_subprocess_spawn_kwargs(),
    )
    await _register_process_for_current_job(process.pid)

    stdin, stderr_pipe = process.stdin, process.stderr
    assert stdin is not None and stderr_pipe is not None

    async def drive() -> Tuple[int, bytes]:
        stderr = asyncio.ensure_future(stderr_pipe.read())
        try:
            await feed(stdin)
            stdin.close()
            await stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError):
            pass  # The command exited early; its status says why.
        return await process.wait(), await stderr

    try:
        returncode, stderr_bytes = await asyncio.wait_for(drive(), timeout)
    except asyncio.TimeoutError:
        _kill_process_tree(process)
        await process.wait()
        _record_command_failure(command, -1, "timed out")
        raise ProcessException(
            f"Command timed out after {timeout}s: {' '.join(command)}",
            ProcessResult(-1, stderr="Command timed out", command=command, timeout_occurred=True),
        ) from None
    except BaseException:
        _kill_process_tree(process)
        await process.wait()
        raise
    finally:
        await _unregister_process_for_current_job(process.pid)

    if returncode != 0:
        stderr = stderr_bytes.decode(errors="replace")
        _record_command_failure(command, returncode, stderr)
        raise ProcessException(
            f"Command failed: {' '.join(command)} - {stderr.strip()}",
            ProcessResult(returncode, stderr=stderr, command=command),
        )
    console.print(f"[green]{log_desc} completed successfully[/green]")


async def run_command_with_file_output(
    *args: str,
    output_file: Union[str, Path],
    cwd: Optional[Union[str, Path]] = None,
    timeout: Optional[float] = None,
    env: Optional[Dict[str, str]] = None,
    description: Optional[str] = None,
    quiet: bool = False,
) -> ProcessResult:
    """
    Run a command and redirect stdout to a file.

    Args:
        *args: Command and arguments
        output_file: File to write stdout to
        cwd: Working directory
        timeout: Command timeout in seconds
        env: Environment variables to add/override
        description: Human-readable description for logging
        quiet: Whether to suppress progress logging

    Returns:
        ProcessResult (stdout will be empty since it was redirected)
    """
    command = list(args)
    log_desc = description or f"Running {command[0]}"
    process = None

    if not quiet:
        console.print(f"[blue]{log_desc} (output to {output_file})...[/blue]")

    # Prepare environment
    process_env = os.environ.copy()
    if env:
        process_env.update(env)

    try:
        # Open output file
        with open(output_file, 'w') as output_f:
            # Create and run process
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(cwd) if cwd else None,
                stdout=output_f,
                stderr=asyncio.subprocess.PIPE,
                env=process_env,
                **_subprocess_spawn_kwargs(),
            )
            await _register_process_for_current_job(process.pid)

            # Wait for completion with timeout
            _, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )

        # Decode stderr
        stderr = stderr_bytes.decode() if stderr_bytes else ""

        result = ProcessResult(
            returncode=process.returncode,
            stdout="",  # Redirected to file
            stderr=stderr,
            command=command,
        )

        if not result.success:
            _record_command_failure(command, result.returncode, stderr)

        # Log result
        if not quiet:
            if result.success:
                console.print(f"[green]{log_desc} completed successfully[/green]")
            else:
                console.print(f"[red]{log_desc} failed with exit code {result.returncode}[/red]")
                if stderr and len(stderr) < 500:
                    console.print(f"[red]Error: {stderr.strip()}[/red]")

        return result

    except asyncio.TimeoutError:
        # Kill the whole process tree if it's still running
        if process.returncode is None:
            _kill_process_tree(process)
            await process.wait()

        result = ProcessResult(
            returncode=-1,
            stderr="Command timed out",
            command=command,
            timeout_occurred=True,
        )

        _record_command_failure(command, -1, "timed out")

        if not quiet:
            console.print(f"[red]{log_desc} timed out after {timeout}s[/red]")

        return result
    except Exception as e:
        if not quiet:
            console.print(f"[red]{log_desc} failed with exception: {e}[/red]")

        return ProcessResult(
            returncode=-1,
            stderr=str(e),
            command=command,
        )
    finally:
        if process is not None:
            await _unregister_process_for_current_job(process.pid)


# Specialized command runners for common tools

async def run_git_command(
    *args: str,
    cwd: Optional[Union[str, Path]] = None,
    timeout: float = 30.0,
    check: bool = True,
    description: Optional[str] = None,
) -> ProcessResult:
    """Run a git command with standard settings."""
    return await run_command(
        "git", *args,
        cwd=cwd,
        timeout=timeout,
        check=check,
        description=description or f"Git {args[0] if args else 'command'}",
    )


async def run_extraction_command(
    tool: str,
    *args: str,
    cwd: Optional[Union[str, Path]] = None,
    timeout: float = 600.0,
    quiet: bool = True,
    description: Optional[str] = None,
) -> ProcessResult:
    """Run an extraction tool command with standard settings."""
    return await run_command(
        tool, *args,
        cwd=cwd,
        timeout=timeout,
        capture_output=True,
        check=False,  # Extraction tools often have non-zero exit codes for warnings
        quiet=quiet,
        description=description or f"Extraction with {tool}",
    )


async def run_download_command(
    tool: str,
    *args: str,
    cwd: Optional[Union[str, Path]] = None,
    timeout: float = 600.0,
    description: Optional[str] = None,
) -> ProcessResult:
    """Run a download command with standard settings."""
    return await run_command(
        tool, *args,
        cwd=cwd,
        timeout=timeout,
        capture_output=True,
        check=False,  # Allow handling download failures gracefully
        description=description or f"Download with {tool}",
    )


async def run_analysis_command(
    tool: str,
    *args: str,
    output_file: Optional[Union[str, Path]] = None,
    cwd: Optional[Union[str, Path]] = None,
    timeout: float = 60.0,
    description: Optional[str] = None,
) -> ProcessResult:
    """Run an analysis tool command."""
    if output_file:
        return await run_command_with_file_output(
            tool, *args,
            output_file=output_file,
            cwd=cwd,
            timeout=timeout,
            description=description or f"Analysis with {tool}",
        )
    else:
        return await run_command(
            tool, *args,
            cwd=cwd,
            timeout=timeout,
            capture_output=True,
            check=False,
            description=description or f"Analysis with {tool}",
        )


class ProcessException(Exception):
    """Exception raised by process execution failures."""

    def __init__(self, message: str, result: Optional[ProcessResult] = None):
        super().__init__(message)
        self.result = result


# Utility functions for common subprocess patterns

def format_file_size(size_bytes: int) -> str:
    """Format file size in human readable format."""
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size_bytes < 1024.0:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.1f} TB"


async def check_tool_available(tool: str) -> bool:
    """Check if a command-line tool is available."""
    import shutil
    return shutil.which(tool) is not None


async def find_files_in_directory(
    directory: Union[str, Path],
    pattern: str = "*",
    file_type: str = "f",  # f=files, d=directories
    max_depth: Optional[int] = None,
) -> List[Path]:
    """Find files/directories using the find command."""
    find_args = ["."]

    if max_depth is not None:
        find_args.extend(["-maxdepth", str(max_depth)])

    find_args.extend(["-type", file_type, "-name", pattern])

    result = await run_command(
        "find", *find_args,
        cwd=directory,
        timeout=30.0,
        quiet=True,
    )

    if result.success and result.stdout:
        paths = []
        for line in result.stdout.strip().split('\n'):
            if line.strip():
                # Convert relative path to absolute
                abs_path = Path(directory) / line.strip().lstrip('./')
                paths.append(abs_path)
        return paths

    return []
