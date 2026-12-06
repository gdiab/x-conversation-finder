"""Single-command headless runner for x-conversation-finder.

Starts and supervises up to three local processes from the repository root:
1. ``temporal server start-dev`` (unless ``--no-temporal`` is set or a server is
   already listening on ``TEMPORAL_HOST``)
2. ``sys.executable -m backend.worker``
3. ``sys.executable -m backend.api``

Polls ``GET {api_url}/api/health`` until HTTP 200 ``{"status": "ok"}``, streams
prefixed logs (or writes per-service files under ``--log-dir``), and shuts down
spawned processes cleanly in reverse order (``api`` -> ``worker`` -> ``temporal``)
on ``SIGINT``/``SIGTERM``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, TextIO, Union
from urllib.parse import urlsplit

import httpx

from backend.config.settings import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TEMPORAL_HOST = "localhost:7233"
DEFAULT_TEMPORAL_PORT = 7233
DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 8000
DEFAULT_READY_TIMEOUT_SEC = 30.0
DEFAULT_POLL_INTERVAL_SEC = 0.25
DEFAULT_SHUTDOWN_TIMEOUT_SEC = 5.0

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE_OR_DEPENDENCY = 2


class ProcessLike(Protocol):
    """Minimal subprocess.Popen interface used by the headless supervisor."""

    pid: int
    stdout: Optional[Any]

    def poll(self) -> Optional[int]: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: Optional[float] = None) -> int: ...


ProcessLauncher = Callable[..., ProcessLike]


@dataclass
class _ManagedProcess:
    name: str
    proc: ProcessLike
    cmd: List[str]
    log_file: Optional[TextIO] = None
    reader_thread: Optional[threading.Thread] = None


def _parse_host_port(value: str, default_port: int = DEFAULT_TEMPORAL_PORT) -> tuple[str, int]:
    """Parse ``host[:port]`` (including IPv6 ``[::1]:7233``) into ``(host, port)``."""
    raw = value.strip()
    if "://" in raw:
        parts = urlsplit(raw)
    else:
        parts = urlsplit(f"//{raw}")
    host = parts.hostname or "127.0.0.1"
    port = parts.port if parts.port is not None else default_port
    return host, port


def _load_settings_defaults(root: Path) -> tuple[str, str, int]:
    """Read ``(temporal_host, api_host, api_port)`` from Settings (.env + env)."""
    env_file = root / ".env"
    try:
        settings = Settings(_env_file=env_file if env_file.exists() else None)
        return settings.temporal_host, settings.api_host, settings.api_port
    except Exception:
        temporal_host = os.environ.get("TEMPORAL_HOST", DEFAULT_TEMPORAL_HOST)
        api_host = os.environ.get("API_HOST", DEFAULT_API_HOST)
        try:
            api_port = int(os.environ.get("API_PORT", str(DEFAULT_API_PORT)))
        except ValueError:
            api_port = DEFAULT_API_PORT
        return temporal_host, api_host, api_port


def _resolve_api_url(api_url: Optional[str], api_host: str, api_port: int) -> str:
    if api_url:
        return api_url.rstrip("/")
    env_url = os.environ.get("XCF_API_URL")
    if env_url:
        return env_url.rstrip("/")
    connect_host = "127.0.0.1" if api_host in ("", "0.0.0.0", "::") else api_host
    if ":" in connect_host and not connect_host.startswith("["):
        connect_host = f"[{connect_host}]"
    return f"http://{connect_host}:{api_port}"


def _parse_api_url(api_url: str) -> tuple[str, int]:
    parts = urlsplit(api_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Invalid API URL {api_url!r}: expected http(s)://host[:port].")
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return parts.hostname, port


def _default_tcp_check(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _default_health_check(api_url: str) -> bool:
    url = f"{api_url.rstrip('/')}/api/health"
    try:
        response = httpx.get(url, timeout=2.0)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


def _default_launch_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Dict[str, str],
    stdout: Any,
    stderr: Any,
) -> subprocess.Popen:
    return subprocess.Popen(
        list(cmd),
        cwd=str(cwd),
        env=env,
        stdout=stdout,
        stderr=stderr,
        text=True,
        bufsize=1,
        errors="replace",
    )


def _write_line(stream: TextIO, lock: threading.Lock, text: str) -> None:
    line = text if text.endswith("\n") else f"{text}\n"
    with lock:
        stream.write(line)
        stream.flush()


def _stream_child_output(
    service_name: str,
    pipe: Any,
    target_stream: TextIO,
    lock: threading.Lock,
) -> None:
    try:
        for raw_line in pipe:
            if isinstance(raw_line, bytes):
                line = raw_line.decode("utf-8", errors="replace")
            else:
                line = str(raw_line)
            _write_line(target_stream, lock, f"[{service_name}] {line}")
    except Exception:
        # Pipe closed during shutdown; ignore.
        pass
    finally:
        close = getattr(pipe, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _build_temporal_command(temporal_bin: str, temporal_port: int) -> List[str]:
    cmd = [temporal_bin, "server", "start-dev"]
    if temporal_port != DEFAULT_TEMPORAL_PORT:
        cmd.extend(["--port", str(temporal_port)])
    return cmd


def _stop_children(
    children: Sequence[_ManagedProcess],
    *,
    shutdown_timeout: float,
    out: TextIO,
    err: TextIO,
    write_lock: threading.Lock,
) -> None:
    """Terminate spawned children in reverse startup order, force-killing stragglers."""
    for child in reversed(children):
        if child.proc.poll() is None:
            _write_line(out, write_lock, f"[supervisor] Stopping {child.name}...")
            try:
                child.proc.terminate()
            except OSError:
                pass
            try:
                child.proc.wait(timeout=shutdown_timeout)
            except (subprocess.TimeoutExpired, TimeoutError):
                _write_line(
                    err,
                    write_lock,
                    f"[supervisor] {child.name} did not exit after {shutdown_timeout:.1f}s; force-killing.",
                )
                try:
                    child.proc.kill()
                except OSError:
                    pass
                try:
                    child.proc.wait(timeout=shutdown_timeout)
                except (subprocess.TimeoutExpired, TimeoutError):
                    pass

        if child.reader_thread is not None and child.reader_thread.is_alive():
            child.reader_thread.join(timeout=1.0)

        if child.log_file is not None:
            try:
                child.log_file.close()
            except OSError:
                pass


def _find_exited_child(children: Sequence[_ManagedProcess]) -> Optional[tuple[_ManagedProcess, int]]:
    for child in children:
        rc = child.proc.poll()
        if rc is not None:
            return child, rc
    return None


def run_headless(
    *,
    api_url: Optional[str] = None,
    temporal_host: Optional[str] = None,
    no_temporal: bool = False,
    ready_timeout: float = DEFAULT_READY_TIMEOUT_SEC,
    log_dir: Optional[Union[str, Path]] = None,
    repo_root: Optional[Path] = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SEC,
    shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_SEC,
    process_launcher: ProcessLauncher = _default_launch_process,
    health_check: Callable[[str], bool] = _default_health_check,
    tcp_check: Callable[[str, int], bool] = _default_tcp_check,
    which: Callable[[str], Optional[str]] = shutil.which,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    stop_event: Optional[threading.Event] = None,
    on_ready: Optional[Callable[[], None]] = None,
    signal_registrar: Optional[Callable[[int, Any], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    python_executable: Optional[str] = None,
) -> int:
    """Supervise Temporal (optional), worker, and API as a single headless stack."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    write_lock = threading.Lock()

    if not math.isfinite(ready_timeout) or ready_timeout <= 0:
        _write_line(err, write_lock, f"Error: --ready-timeout must be a positive number, got {ready_timeout!r}.")
        return EXIT_USAGE_OR_DEPENDENCY

    root = (repo_root if repo_root is not None else REPO_ROOT).resolve()
    default_temporal_host, default_api_host, default_api_port = _load_settings_defaults(root)

    resolved_temporal_host = (temporal_host or default_temporal_host).strip()
    try:
        t_host, t_port = _parse_host_port(resolved_temporal_host, DEFAULT_TEMPORAL_PORT)
    except ValueError as exc:
        _write_line(err, write_lock, f"Error: invalid Temporal host {resolved_temporal_host!r}: {exc}")
        return EXIT_USAGE_OR_DEPENDENCY

    resolved_api_url = _resolve_api_url(api_url, default_api_host, default_api_port)
    try:
        resolved_api_host, resolved_api_port = _parse_api_url(resolved_api_url)
    except ValueError as exc:
        _write_line(err, write_lock, f"Error: {exc}")
        return EXIT_USAGE_OR_DEPENDENCY

    log_dir_path: Optional[Path] = None
    if log_dir is not None:
        log_dir_path = Path(log_dir)
        try:
            log_dir_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _write_line(err, write_lock, f"Error: could not create log directory '{log_dir_path}': {exc}")
            return EXIT_USAGE_OR_DEPENDENCY

    py_exe = python_executable or sys.executable
    base_env = os.environ.copy()
    base_env["PYTHONUNBUFFERED"] = "1"
    base_env["TEMPORAL_HOST"] = resolved_temporal_host
    base_env["TEMPORAL_ADDRESS"] = resolved_temporal_host
    base_env["API_HOST"] = resolved_api_host
    base_env["API_PORT"] = str(resolved_api_port)

    shutdown_event = stop_event if stop_event is not None else threading.Event()
    received_signal: List[int] = []

    def _handle_signal(signum: int, _frame: Any = None) -> None:
        received_signal.append(signum)
        shutdown_event.set()

    installed_handlers: Dict[int, Any] = {}
    registrar = signal_registrar if signal_registrar is not None else signal.signal
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            installed_handlers[sig] = registrar(sig, _handle_signal)
        except ValueError:
            # Running outside the main thread; callers can still use stop_event.
            pass

    children: List[_ManagedProcess] = []

    def _spawn(name: str, cmd: List[str]) -> _ManagedProcess:
        log_file: Optional[TextIO] = None
        if log_dir_path is not None:
            log_path = log_dir_path / f"{name}.log"
            log_file = log_path.open("a", encoding="utf-8", buffering=1)
            child_stdout: Any = log_file
        else:
            child_stdout = subprocess.PIPE

        try:
            proc = process_launcher(
                cmd,
                cwd=root,
                env=base_env,
                stdout=child_stdout,
                stderr=subprocess.STDOUT,
            )
        except Exception:
            if log_file is not None:
                try:
                    log_file.close()
                except OSError:
                    pass
            raise

        reader_thread: Optional[threading.Thread] = None
        if log_dir_path is None and getattr(proc, "stdout", None) is not None:
            reader_thread = threading.Thread(
                target=_stream_child_output,
                args=(name, proc.stdout, out, write_lock),
                name=f"headless-log-{name}",
                daemon=True,
            )
            reader_thread.start()

        managed = _ManagedProcess(
            name=name,
            proc=proc,
            cmd=cmd,
            log_file=log_file,
            reader_thread=reader_thread,
        )
        children.append(managed)
        return managed

    try:
        if log_dir_path is not None:
            _write_line(out, write_lock, f"[supervisor] Writing per-service logs to {log_dir_path}")

        deadline = clock() + ready_timeout

        # 1. Temporal dev server (optional)
        if no_temporal:
            _write_line(
                out,
                write_lock,
                f"[supervisor] --no-temporal set; expecting Temporal at {resolved_temporal_host}.",
            )
        elif tcp_check(t_host, t_port):
            _write_line(
                out,
                write_lock,
                f"[supervisor] Reusing existing Temporal server at {resolved_temporal_host} (will not stop it on shutdown).",
            )
        else:
            temporal_bin = which("temporal")
            if not temporal_bin:
                _write_line(
                    err,
                    write_lock,
                    (
                        f"Error: 'temporal' CLI not found on PATH and no Temporal server is listening at "
                        f"{resolved_temporal_host}. Install the Temporal CLI (e.g. 'brew install temporal' or "
                        f"https://docs.temporal.io/cli), start Temporal separately, or pass --no-temporal."
                    ),
                )
                return EXIT_USAGE_OR_DEPENDENCY

            temporal_cmd = _build_temporal_command(temporal_bin, t_port)
            _write_line(out, write_lock, f"[supervisor] Starting Temporal dev server ({resolved_temporal_host})...")
            try:
                _spawn("temporal", temporal_cmd)
            except OSError as exc:
                _write_line(err, write_lock, f"Error: failed to launch Temporal CLI: {exc}")
                return EXIT_USAGE_OR_DEPENDENCY

            # Wait for Temporal TCP port before launching worker and API so they can connect immediately.
            while not shutdown_event.is_set():
                exited = _find_exited_child(children)
                if exited is not None:
                    child, rc = exited
                    _write_line(
                        err,
                        write_lock,
                        f"Error: {child.name} exited unexpectedly with code {rc} before becoming ready.",
                    )
                    return EXIT_ERROR
                if tcp_check(t_host, t_port):
                    _write_line(out, write_lock, f"[supervisor] Temporal listening on {resolved_temporal_host}.")
                    break
                remaining = deadline - clock()
                if remaining <= 0:
                    _write_line(
                        err,
                        write_lock,
                        f"Error: timed out after {ready_timeout:.1f}s waiting for Temporal at {resolved_temporal_host}.",
                    )
                    return EXIT_ERROR
                shutdown_event.wait(timeout=min(poll_interval, remaining))

            if shutdown_event.is_set():
                return EXIT_OK

        # 2. Temporal worker
        _write_line(out, write_lock, "[supervisor] Starting worker (python -m backend.worker)...")
        try:
            _spawn("worker", [py_exe, "-m", "backend.worker"])
        except OSError as exc:
            _write_line(err, write_lock, f"Error: failed to launch worker: {exc}")
            return EXIT_ERROR

        # 3. FastAPI server
        _write_line(out, write_lock, f"[supervisor] Starting API (python -m backend.api at {resolved_api_url})...")
        try:
            _spawn("api", [py_exe, "-m", "backend.api"])
        except OSError as exc:
            _write_line(err, write_lock, f"Error: failed to launch API: {exc}")
            return EXIT_ERROR

        # 4. Poll GET {api_url}/api/health until HTTP 200 status=="ok"
        ready = False
        while not shutdown_event.is_set():
            exited = _find_exited_child(children)
            if exited is not None:
                child, rc = exited
                _write_line(
                    err,
                    write_lock,
                    f"Error: {child.name} exited unexpectedly with code {rc} before stack became ready.",
                )
                return EXIT_ERROR

            if health_check(resolved_api_url):
                ready = True
                break

            remaining = deadline - clock()
            if remaining <= 0:
                _write_line(
                    err,
                    write_lock,
                    f"Error: timed out after {ready_timeout:.1f}s waiting for {resolved_api_url}/api/health.",
                )
                return EXIT_ERROR

            shutdown_event.wait(timeout=min(poll_interval, remaining))

        if shutdown_event.is_set() and not ready:
            return EXIT_OK

        _write_line(
            out,
            write_lock,
            f"[supervisor] Stack ready! API: {resolved_api_url} (health: {resolved_api_url}/api/health)",
        )
        if on_ready is not None:
            on_ready()

        # 5. Supervise until signal/stop_event or unexpected child exit
        while not shutdown_event.is_set():
            exited = _find_exited_child(children)
            if exited is not None:
                child, rc = exited
                _write_line(
                    err,
                    write_lock,
                    f"Error: {child.name} exited unexpectedly with code {rc}; shutting down stack.",
                )
                return EXIT_ERROR
            shutdown_event.wait(timeout=poll_interval)

        if received_signal:
            sig_name = signal.Signals(received_signal[0]).name
            _write_line(out, write_lock, f"[supervisor] Received {sig_name}; shutting down...")
        else:
            _write_line(out, write_lock, "[supervisor] Shutdown requested; stopping services...")
        return EXIT_OK
    finally:
        _stop_children(
            children,
            shutdown_timeout=shutdown_timeout,
            out=out,
            err=err,
            write_lock=write_lock,
        )
        for sig, prev in installed_handlers.items():
            try:
                registrar(sig, prev)
            except ValueError:
                pass


# ---------- CLI / argparse integration ----------


def _add_up_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-temporal",
        action="store_true",
        help="Do not start a local Temporal dev server (expect Temporal to already be running)",
    )
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT_SEC,
        help=f"Seconds to wait for /api/health to report status=ok (default: {int(DEFAULT_READY_TIMEOUT_SEC)})",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for per-service log files (temporal.log, worker.log, api.log) instead of stdout streaming",
    )
    parser.add_argument(
        "--temporal-host",
        default=None,
        help=f"Temporal host:port to check/connect (default: $TEMPORAL_HOST or {DEFAULT_TEMPORAL_HOST})",
    )


def _cmd_up(
    args: argparse.Namespace,
    client: Optional[httpx.Client] = None,
    **_kw: Any,
) -> tuple[Any, str, int]:
    """Handler for ``xcf up`` matching ``backend/cli.py``'s command contract."""
    del client
    json_mode = bool(getattr(args, "json", False))
    api_url = getattr(args, "api_url", None)
    stream_out = sys.stderr if json_mode else sys.stdout
    exit_code = run_headless(
        api_url=api_url,
        temporal_host=args.temporal_host,
        no_temporal=bool(args.no_temporal),
        ready_timeout=args.ready_timeout,
        log_dir=args.log_dir,
        stdout=stream_out,
        stderr=sys.stderr,
    )
    _, default_api_host, default_api_port = _load_settings_defaults(REPO_ROOT)
    resolved_url = _resolve_api_url(api_url, default_api_host, default_api_port)
    payload = {
        "status": "stopped" if exit_code == EXIT_OK else "error",
        "exit_code": exit_code,
        "api_url": resolved_url,
    }
    text = (
        "Headless stack stopped."
        if exit_code == EXIT_OK
        else f"Headless stack exited with code {exit_code}."
    )
    return payload, text, exit_code


def add_up_subparser(
    subparsers: argparse._SubParsersAction,
    common_parser: Optional[argparse.ArgumentParser] = None,
) -> argparse.ArgumentParser:
    """Register the ``up`` subcommand on ``backend/cli.py``'s subparsers group."""
    parents = [common_parser] if common_parser is not None else []
    p_up = subparsers.add_parser(
        "up",
        help="Start Temporal (if needed), worker, and API as a single headless stack",
        parents=parents,
    )
    _add_up_arguments(p_up)
    p_up.set_defaults(handler=_cmd_up)
    return p_up


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.headless",
        description="Start Temporal (if needed), worker, and API as a single headless stack.",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help=f"Base URL of the API server (default: $XCF_API_URL or http://{DEFAULT_API_HOST}:{DEFAULT_API_PORT})",
    )
    _add_up_arguments(parser)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run_headless(
        api_url=args.api_url,
        temporal_host=args.temporal_host,
        no_temporal=bool(args.no_temporal),
        ready_timeout=args.ready_timeout,
        log_dir=args.log_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
