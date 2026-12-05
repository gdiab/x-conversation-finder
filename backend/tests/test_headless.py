"""Unit tests for the single-command headless runner (`backend/headless.py`).

All tests inject fake process launchers, TCP/health checks, `which`, and signal
registrars so they run in milliseconds with zero real subprocesses or Temporal.
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path
import signal
import subprocess
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

import httpx
import pytest

from backend.cli import _make_common_parser
from backend.headless import (
    DEFAULT_READY_TIMEOUT_SEC,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE_OR_DEPENDENCY,
    _default_health_check,
    add_up_subparser,
    build_parser,
    run_headless,
)


class FakeProcess:
    """In-memory subprocess.Popen double recording lifecycle calls in order."""

    def __init__(
        self,
        name: str,
        cmd: List[str],
        *,
        pid: int,
        events: List[tuple[str, str]],
        stdout_text: Optional[str] = None,
        returncode: Optional[int] = None,
        ignore_terminate: bool = False,
        log_file: Optional[Any] = None,
    ) -> None:
        self.name = name
        self.cmd = list(cmd)
        self.pid = pid
        self._events = events
        self._returncode = returncode
        self._ignore_terminate = ignore_terminate
        self.terminated = False
        self.killed = False
        self.stdout = io.StringIO(stdout_text) if (log_file is None and stdout_text is not None) else None
        if log_file is not None and stdout_text:
            log_file.write(stdout_text)
            log_file.flush()

    def crash(self, code: int = 1) -> None:
        self._returncode = code

    def poll(self) -> Optional[int]:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        self._events.append(("terminate", self.name))
        if not self._ignore_terminate and self._returncode is None:
            self._returncode = 0

    def kill(self) -> None:
        self.killed = True
        self._events.append(("kill", self.name))
        if self._returncode is None:
            self._returncode = -9

    def wait(self, timeout: Optional[float] = None) -> int:
        if self._returncode is None:
            raise subprocess.TimeoutExpired(self.cmd, timeout or 0)
        return self._returncode


def _service_name_for_cmd(cmd: Sequence[str]) -> str:
    if "server" in cmd and "start-dev" in cmd:
        return "temporal"
    if "backend.worker" in cmd:
        return "worker"
    if "backend.api" in cmd:
        return "api"
    return "unknown"


class FakeLauncher:
    """Injectable process launcher that tracks spawned commands, envs, and procs."""

    def __init__(
        self,
        *,
        stdout_by_service: Optional[Dict[str, str]] = None,
        initial_rc: Optional[Dict[str, int]] = None,
        ignore_terminate: Optional[set[str]] = None,
    ) -> None:
        self.stdout_by_service = stdout_by_service or {}
        self.initial_rc = initial_rc or {}
        self.ignore_terminate = ignore_terminate or set()
        self.events: List[tuple[str, str]] = []
        self.spawned: List[FakeProcess] = []
        self.by_name: Dict[str, FakeProcess] = {}
        self.cwds: Dict[str, Path] = {}
        self.envs: Dict[str, Dict[str, str]] = {}
        self.stdout_args: Dict[str, Any] = {}

    def __call__(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path,
        env: Dict[str, str],
        stdout: Any,
        stderr: Any,
    ) -> FakeProcess:
        name = _service_name_for_cmd(cmd)
        self.events.append(("start", name))
        log_file = stdout if hasattr(stdout, "write") else None
        text = self.stdout_by_service.get(name)
        proc = FakeProcess(
            name,
            list(cmd),
            pid=1000 + len(self.spawned) + 1,
            events=self.events,
            stdout_text=text,
            returncode=self.initial_rc.get(name),
            ignore_terminate=name in self.ignore_terminate,
            log_file=log_file,
        )
        self.spawned.append(proc)
        self.by_name[name] = proc
        self.cwds[name] = cwd
        self.envs[name] = dict(env)
        self.stdout_args[name] = stdout
        return proc


class FakeSignalRegistrar:
    """Captures signal.signal registrations without modifying process-wide handlers."""

    def __init__(self) -> None:
        self.current: Dict[int, Any] = {
            signal.SIGINT: "prev_sigint",
            signal.SIGTERM: "prev_sigterm",
        }
        self.history: List[tuple[int, Any]] = []

    def __call__(self, sig: int, handler: Any) -> Any:
        prev = self.current.get(sig)
        self.current[sig] = handler
        self.history.append((sig, handler))
        return prev

    def emit(self, sig: int) -> None:
        handler = self.current[sig]
        assert callable(handler), f"No callable handler installed for {sig}"
        handler(sig, None)


def test_normal_startup_streams_prefixed_logs_and_stops_in_reverse_order_on_sigint(tmp_path):
    launcher = FakeLauncher(
        stdout_by_service={
            "temporal": "temporal ready\n",
            "worker": "worker polling\n",
            "api": "uvicorn listening\n",
        }
    )
    sigreg = FakeSignalRegistrar()
    health_calls = {"count": 0}

    def fake_tcp(host: str, port: int) -> bool:
        assert (host, port) == ("localhost", 7233)
        return "temporal" in launcher.by_name

    def fake_health(url: str) -> bool:
        assert url == "http://127.0.0.1:8000"
        health_calls["count"] += 1
        return health_calls["count"] >= 2

    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        shutdown_timeout=0.05,
        process_launcher=launcher,
        health_check=fake_health,
        tcp_check=fake_tcp,
        which=lambda name: "/usr/local/bin/temporal" if name == "temporal" else None,
        stdout=out,
        stderr=err,
        signal_registrar=sigreg,
        on_ready=lambda: sigreg.emit(signal.SIGINT),
        python_executable="/fake/python",
    )

    assert code == EXIT_OK
    assert err.getvalue() == ""
    assert [p.name for p in launcher.spawned] == ["temporal", "worker", "api"]
    assert launcher.by_name["temporal"].cmd == ["/usr/local/bin/temporal", "server", "start-dev"]
    assert launcher.by_name["worker"].cmd == ["/fake/python", "-m", "backend.worker"]
    assert launcher.by_name["api"].cmd == ["/fake/python", "-m", "backend.api"]
    assert all(cwd == tmp_path.resolve() for cwd in launcher.cwds.values())

    # Reverse-order shutdown: api -> worker -> temporal
    assert launcher.events == [
        ("start", "temporal"),
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "worker"),
        ("terminate", "temporal"),
    ]
    # Previous signal handlers restored after exit
    assert sigreg.current[signal.SIGINT] == "prev_sigint"
    assert sigreg.current[signal.SIGTERM] == "prev_sigterm"

    output = out.getvalue()
    assert "[temporal] temporal ready" in output
    assert "[worker] worker polling" in output
    assert "[api] uvicorn listening" in output
    assert "Stack ready!" in output
    assert "SIGINT" in output


def test_shutdown_on_sigterm_force_kills_straggler(tmp_path):
    launcher = FakeLauncher(ignore_terminate={"worker"})
    sigreg = FakeSignalRegistrar()
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        shutdown_timeout=0.01,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=lambda _h, _p: "temporal" in launcher.by_name,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=sigreg,
        on_ready=lambda: sigreg.emit(signal.SIGTERM),
    )

    assert code == EXIT_OK
    assert launcher.events == [
        ("start", "temporal"),
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "worker"),
        ("kill", "worker"),
        ("terminate", "temporal"),
    ]
    assert launcher.by_name["worker"].killed is True
    assert "force-killing" in err.getvalue()
    assert "SIGTERM" in out.getvalue()


def test_reuses_existing_temporal_without_spawning_or_killing_it(tmp_path):
    launcher = FakeLauncher()
    stop_event = threading.Event()
    which_called = False

    def fake_which(_name: str) -> Optional[str]:
        nonlocal which_called
        which_called = True
        return None

    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=lambda _h, _p: True,
        which=fake_which,
        stdout=out,
        stderr=err,
        stop_event=stop_event,
        on_ready=stop_event.set,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_OK
    assert err.getvalue() == ""
    assert which_called is False
    assert [p.name for p in launcher.spawned] == ["worker", "api"]
    assert launcher.events == [
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "worker"),
    ]
    assert "Reusing existing Temporal server at localhost:7233" in out.getvalue()


def test_no_temporal_mode_skips_tcp_check_and_temporal_spawn(tmp_path):
    launcher = FakeLauncher()
    stop_event = threading.Event()
    tcp_called = False
    which_called = False

    def fake_tcp(_h: str, _p: int) -> bool:
        nonlocal tcp_called
        tcp_called = True
        return False

    def fake_which(_name: str) -> Optional[str]:
        nonlocal which_called
        which_called = True
        return None

    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        no_temporal=True,
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=fake_tcp,
        which=fake_which,
        stdout=out,
        stderr=err,
        stop_event=stop_event,
        on_ready=stop_event.set,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_OK
    assert err.getvalue() == ""
    assert tcp_called is False
    assert which_called is False
    assert [p.name for p in launcher.spawned] == ["worker", "api"]
    assert launcher.events == [
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "worker"),
    ]
    assert "--no-temporal" in out.getvalue()


def test_missing_temporal_binary_returns_exit_2_with_no_leaked_children(tmp_path):
    launcher = FakeLauncher()
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=lambda _h, _p: False,
        which=lambda _name: None,
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_USAGE_OR_DEPENDENCY
    assert launcher.spawned == []
    err_text = err.getvalue()
    assert "temporal" in err_text
    assert "--no-temporal" in err_text
    assert "localhost:7233" in err_text


@pytest.mark.parametrize("crashing_service", ["worker", "api"])
def test_early_child_crash_before_ready_aborts_and_cleans_up(tmp_path, crashing_service):
    launcher = FakeLauncher(initial_rc={crashing_service: 1})
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: False,
        tcp_check=lambda _h, _p: "temporal" in launcher.by_name,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_ERROR
    assert f"{crashing_service} exited unexpectedly with code 1" in err.getvalue()

    # Remaining living children must be terminated in reverse order
    if crashing_service == "worker":
        assert launcher.events == [
            ("start", "temporal"),
            ("start", "worker"),
            ("start", "api"),
            ("terminate", "api"),
            ("terminate", "temporal"),
        ]
    else:
        assert launcher.events == [
            ("start", "temporal"),
            ("start", "worker"),
            ("start", "api"),
            ("terminate", "worker"),
            ("terminate", "temporal"),
        ]


def test_temporal_early_crash_aborts_before_starting_worker_or_api(tmp_path):
    launcher = FakeLauncher(initial_rc={"temporal": 2})
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: False,
        tcp_check=lambda _h, _p: False,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_ERROR
    assert [p.name for p in launcher.spawned] == ["temporal"]
    assert "temporal exited unexpectedly with code 2" in err.getvalue()


def test_child_crash_after_ready_stops_remaining_children(tmp_path):
    launcher = FakeLauncher()
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=lambda _h, _p: "temporal" in launcher.by_name,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
        on_ready=lambda: launcher.by_name["worker"].crash(137),
    )

    assert code == EXIT_ERROR
    assert "worker exited unexpectedly with code 137" in err.getvalue()
    assert launcher.events == [
        ("start", "temporal"),
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "temporal"),
    ]


def test_readiness_timeout_cleans_up_all_children(tmp_path):
    launcher = FakeLauncher()
    ticks = iter([0.0, 0.2, 0.6, 1.5])
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        ready_timeout=1.0,
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: False,
        tcp_check=lambda _h, _p: "temporal" in launcher.by_name,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
        clock=lambda: next(ticks, 2.0),
    )

    assert code == EXIT_ERROR
    assert "timed out" in err.getvalue().lower()
    assert "http://127.0.0.1:8000/api/health" in err.getvalue()
    assert launcher.events == [
        ("start", "temporal"),
        ("start", "worker"),
        ("start", "api"),
        ("terminate", "api"),
        ("terminate", "worker"),
        ("terminate", "temporal"),
    ]


def test_temporal_startup_timeout_cleans_up_temporal_without_starting_worker_or_api(tmp_path):
    launcher = FakeLauncher()
    ticks = iter([0.0, 0.5, 1.5])
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        ready_timeout=1.0,
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: False,
        tcp_check=lambda _h, _p: False,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        signal_registrar=FakeSignalRegistrar(),
        clock=lambda: next(ticks, 2.0),
    )

    assert code == EXIT_ERROR
    assert "timed out" in err.getvalue().lower()
    assert "localhost:7233" in err.getvalue()
    assert launcher.events == [
        ("start", "temporal"),
        ("terminate", "temporal"),
    ]


def test_log_dir_writes_per_service_files_and_closes_handles(tmp_path):
    log_dir = tmp_path / "service-logs"
    launcher = FakeLauncher(
        stdout_by_service={
            "temporal": "t-line\n",
            "worker": "w-line\n",
            "api": "a-line\n",
        }
    )
    stop_event = threading.Event()
    out = io.StringIO()
    err = io.StringIO()

    code = run_headless(
        api_url="http://127.0.0.1:8000",
        temporal_host="localhost:7233",
        log_dir=log_dir,
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=lambda _url: True,
        tcp_check=lambda _h, _p: "temporal" in launcher.by_name,
        which=lambda _name: "temporal",
        stdout=out,
        stderr=err,
        stop_event=stop_event,
        on_ready=stop_event.set,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_OK
    assert err.getvalue() == ""
    assert (log_dir / "temporal.log").read_text(encoding="utf-8") == "t-line\n"
    assert (log_dir / "worker.log").read_text(encoding="utf-8") == "w-line\n"
    assert (log_dir / "api.log").read_text(encoding="utf-8") == "a-line\n"
    # File handles passed to launcher are closed after shutdown
    for svc in ("temporal", "worker", "api"):
        assert launcher.stdout_args[svc].closed is True
    # Child lines were NOT mixed into supervisor stdout
    assert "[temporal]" not in out.getvalue()
    assert "[worker]" not in out.getvalue()
    assert "[api]" not in out.getvalue()


def test_custom_temporal_port_and_api_url_propagate_to_children(tmp_path):
    launcher = FakeLauncher()
    stop_event = threading.Event()
    seen_health_urls: List[str] = []

    def fake_health(url: str) -> bool:
        seen_health_urls.append(url)
        return True

    code = run_headless(
        api_url="http://127.0.0.1:8123/",
        temporal_host="127.0.0.1:7243",
        repo_root=tmp_path,
        poll_interval=0.001,
        process_launcher=launcher,
        health_check=fake_health,
        tcp_check=lambda h, p: (h, p) == ("127.0.0.1", 7243) and "temporal" in launcher.by_name,
        which=lambda _name: "/opt/bin/temporal",
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stop_event=stop_event,
        on_ready=stop_event.set,
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_OK
    assert seen_health_urls == ["http://127.0.0.1:8123"]
    assert launcher.by_name["temporal"].cmd == [
        "/opt/bin/temporal",
        "server",
        "start-dev",
        "--port",
        "7243",
    ]
    for svc in ("temporal", "worker", "api"):
        assert launcher.envs[svc]["TEMPORAL_HOST"] == "127.0.0.1:7243"
        assert launcher.envs[svc]["TEMPORAL_ADDRESS"] == "127.0.0.1:7243"
        assert launcher.envs[svc]["API_HOST"] == "127.0.0.1"
        assert launcher.envs[svc]["API_PORT"] == "8123"


def test_invalid_ready_timeout_returns_exit_2(tmp_path):
    launcher = FakeLauncher()
    err = io.StringIO()

    code = run_headless(
        ready_timeout=0,
        repo_root=tmp_path,
        process_launcher=launcher,
        stderr=err,
        stdout=io.StringIO(),
        signal_registrar=FakeSignalRegistrar(),
    )

    assert code == EXIT_USAGE_OR_DEPENDENCY
    assert launcher.spawned == []
    assert "--ready-timeout" in err.getvalue()


def test_default_health_check_interprets_status_codes_and_payload(monkeypatch):
    def _mock_get(status_code: int, body: Any):
        def _fake_get(url: str, timeout: float = 2.0) -> httpx.Response:
            assert url == "http://127.0.0.1:8000/api/health"
            request = httpx.Request("GET", url)
            if isinstance(body, str):
                return httpx.Response(status_code, text=body, request=request)
            return httpx.Response(status_code, json=body, request=request)

        return _fake_get

    monkeypatch.setattr(httpx, "get", _mock_get(200, {"status": "ok"}))
    assert _default_health_check("http://127.0.0.1:8000/") is True

    monkeypatch.setattr(httpx, "get", _mock_get(200, {"status": "degraded"}))
    assert _default_health_check("http://127.0.0.1:8000") is False

    monkeypatch.setattr(httpx, "get", _mock_get(503, {"status": "degraded"}))
    assert _default_health_check("http://127.0.0.1:8000") is False

    monkeypatch.setattr(httpx, "get", _mock_get(200, "not-json"))
    assert _default_health_check("http://127.0.0.1:8000") is False

    def _connect_error(url: str, timeout: float = 2.0):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "get", _connect_error)
    assert _default_health_check("http://127.0.0.1:8000") is False


def test_add_up_subparser_argument_parsing_and_handler(monkeypatch):
    common = _make_common_parser()
    parser = argparse.ArgumentParser(prog="xcf", parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    add_up_subparser(sub, common)

    # Defaults
    args = parser.parse_args(["up"])
    assert args.command == "up"
    assert args.no_temporal is False
    assert args.ready_timeout == DEFAULT_READY_TIMEOUT_SEC
    assert args.log_dir is None
    assert args.temporal_host is None
    assert callable(args.handler)

    # All flags + shared common flags before and after `up`
    args2 = parser.parse_args(
        [
            "--api-url",
            "http://127.0.0.1:9001",
            "up",
            "--no-temporal",
            "--ready-timeout",
            "45.5",
            "--log-dir",
            "/tmp/xcf-logs",
            "--temporal-host",
            "127.0.0.1:7244",
            "--json",
        ]
    )
    assert args2.api_url == "http://127.0.0.1:9001"
    assert args2.json is True
    assert args2.no_temporal is True
    assert args2.ready_timeout == 45.5
    assert args2.log_dir == "/tmp/xcf-logs"
    assert args2.temporal_host == "127.0.0.1:7244"

    # Handler matches backend/cli.py's (payload, text, exit_code) contract
    captured: Dict[str, Any] = {}

    def _fake_run_headless(**kwargs: Any) -> int:
        captured.update(kwargs)
        return EXIT_OK

    monkeypatch.setattr("backend.headless.run_headless", _fake_run_headless)
    payload, text, exit_code = args2.handler(args2, None)
    assert exit_code == EXIT_OK
    assert payload == {
        "status": "stopped",
        "exit_code": 0,
        "api_url": "http://127.0.0.1:9001",
    }
    assert "stopped" in text.lower()
    assert captured["no_temporal"] is True
    assert captured["ready_timeout"] == 45.5
    assert captured["log_dir"] == "/tmp/xcf-logs"
    assert captured["temporal_host"] == "127.0.0.1:7244"
    assert captured["api_url"] == "http://127.0.0.1:9001"


def test_standalone_build_parser():
    parser = build_parser()
    args = parser.parse_args(
        [
            "--api-url",
            "http://127.0.0.1:8080",
            "--no-temporal",
            "--ready-timeout",
            "15",
            "--log-dir",
            "logs",
            "--temporal-host",
            "localhost:7234",
        ]
    )
    assert args.api_url == "http://127.0.0.1:8080"
    assert args.no_temporal is True
    assert args.ready_timeout == 15.0
    assert args.log_dir == "logs"
    assert args.temporal_host == "localhost:7234"
