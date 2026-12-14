"""Background capture sessions: transition lock, durable state and a detached worker.

A background capture is one detached ``python -m afd _worker`` process plus its files in
``contracts.runtime_dir()``: ``session.json`` describes the live worker, ``ready-<id>`` appears
once its tap is open and ``result-<id>.json`` holds the summary it wrote when it finished.
``session.lock`` serializes every state transition; the worker never takes it, so a start or a
stop can wait for the worker while holding it.  The worker announces how its capture ended
(desktop notification); the commands announce only what they did themselves.
"""
from __future__ import annotations

import errno
import fcntl
import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import contracts


__all__ = ["start", "stop", "toggle", "status", "worker"]


_LOCK_NAME = "session.lock"
_STATE_NAME = "session.json"
_RESULT_TEMPLATE = "result-%s.json"
_LOG_TEMPLATE = "worker-%s.log"
_READY_TEMPLATE = "ready-%s"
_SESSION_FILE_PATTERNS = ("result-*.json", "worker-*.log", "ready-*")
_STOP_TIMEOUT_S = 60.0
# How long `start` watches a new worker for an immediate failure (unknown target, missing
# tool) before it reports the capture as started. A worker still waiting for its target
# (`--wait`) is reported as starting.
_START_GRACE_S = 2.0
_WORKER_START_TIMEOUT_S = 5.0
_POLL_INTERVAL_S = 0.05
_SERVER_STATES = frozenset({"active", "inactive", "stale"})
_DEAD_PROCESS_STATES = frozenset({"Z", "X", "x"})
_NOTIFY_OFF = frozenset({"", "0", "false", "no", "off"})


# --- paths ----------------------------------------------------------------------------------

def _runtime_dir() -> Path:
    # AFD_RUNTIME_DIR may be relative; every path handed to another process is absolute.
    return Path(os.path.abspath(contracts.runtime_dir()))


def _lock_path() -> Path:
    return _runtime_dir() / _LOCK_NAME


def _state_path() -> Path:
    return _runtime_dir() / _STATE_NAME


def _safe_component(value: str) -> str:
    cleaned = "".join(character for character in str(value) if character.isalnum() or character in "._-")
    return cleaned[:80] or "session"


def _result_path(session_id: str) -> Path:
    return _runtime_dir() / (_RESULT_TEMPLATE % _safe_component(session_id))


def _log_path(session_id: str) -> Path:
    return _runtime_dir() / (_LOG_TEMPLATE % _safe_component(session_id))


def _ready_path(session_id: str) -> Path:
    return _runtime_dir() / (_READY_TEMPLATE % _safe_component(session_id))


# --- lock and atomic files ------------------------------------------------------------------

@contextmanager
def _transition_lock() -> Iterator[None]:
    """Hold the non-blocking session transition lock for one state change."""
    handle = os.fdopen(os.open(str(_lock_path()), os.O_RDWR | os.O_CREAT, 0o600), "a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise contracts.Busy("another afd session command is running")
            raise
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    """Replace `path` with one complete JSON document."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = ""
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# --- worker identity ------------------------------------------------------------------------

def _process_start_time(pid: int, proc_root: Optional[Path] = None) -> Optional[str]:
    """Linux /proc start time of `pid`, or None when the process is gone or a zombie."""
    root = Path("/proc") if proc_root is None else Path(proc_root)
    try:
        data = (root / str(int(pid)) / "stat").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    close = data.rfind(") ")
    if close < 0:
        return None
    fields = data[close + 2 :].split()
    if len(fields) < 20 or fields[0] in _DEAD_PROCESS_STATES:
        return None
    return fields[19] or None


def _identity_alive(pid: int, start: str, proc_root: Optional[Path] = None) -> bool:
    """True only for the exact process that recorded this pid and start time."""
    if pid <= 0 or not start or start in ("0", "None"):
        return False
    return _process_start_time(pid, proc_root) == start


def _state_identity(state: Mapping[str, Any]) -> Tuple[int, str]:
    try:
        pid = int(state.get("pid"))
    except (TypeError, ValueError):
        return 0, ""
    start = state.get("start")
    if start is None:
        return 0, ""
    return pid, str(start)


def _state_alive(state: Mapping[str, Any]) -> bool:
    pid, start = _state_identity(state)
    return _identity_alive(pid, start)


def _state_session_id(state: Mapping[str, Any]) -> str:
    value = state.get("session_id")
    return value if isinstance(value, str) and value else ""


def _state_result_path(state: Mapping[str, Any], session_id: str) -> Path:
    value = state.get("result")
    if isinstance(value, str) and value:
        return Path(value)
    return _result_path(session_id)


def _signal_worker(pid: int, start: str) -> bool:
    """SIGTERM the recorded worker, never a process that reused its pid."""
    if not _identity_alive(pid, start):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    return True


# --- audio-server repair (lazy import) -------------------------------------------------------

def _import_server() -> Optional[Any]:
    try:
        return importlib.import_module("afd.server")
    except ImportError:
        return None


def _server_state() -> str:
    module = _import_server()
    if module is None:
        return "inactive"
    value = module.state()
    return value if value in _SERVER_STATES else "inactive"


def _capture_running() -> bool:
    from .runner import capture_running

    return capture_running()


def _repair_server() -> List[str]:
    """Repair the audio server; return what the repair could not put right."""
    # A repair unloads afd's modules and moves streams back: never under a live capture.
    if _capture_running():
        raise contracts.Busy("another afd capture is running")
    module = _import_server()
    if module is None:
        raise contracts.MissingDependency(
            "afd.server is not installed; cannot repair the audio server"
        )
    report = module.repair()
    return [" ".join(str(item).split()) for item in getattr(report, "warnings", ())]


# --- notifications --------------------------------------------------------------------------

def _notifications_enabled() -> bool:
    """AFD_NOTIFY from the config file, overridden by the environment variable."""
    try:
        from . import config as config_module

        value = config_module.load_config().get("AFD_NOTIFY")
    except (ImportError, OSError, UnicodeDecodeError):
        value = os.environ.get("AFD_NOTIFY")
    if value is None:
        return True
    return value.strip().lower() not in _NOTIFY_OFF


def _notify(title: str, body: str) -> None:
    if not _notifications_enabled():
        return
    executable = shutil.which(contracts.tool("notify-send"))
    if not executable:
        return
    try:
        subprocess.run(
            [executable, title, body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


# --- detached worker ------------------------------------------------------------------------

def _python_executable() -> str:
    return sys.executable or "python3"


def _package_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _worker_command(session_id: str, arguments: Sequence[str]) -> List[str]:
    return [
        _python_executable(),
        "-m",
        "afd",
        "_worker",
        session_id,
        "--",
    ] + list(arguments)


def _worker_environment() -> Dict[str, str]:
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = str(_package_root()) + (
        os.pathsep + existing if existing else ""
    )
    environment["PYTHONSAFEPATH"] = "1"
    environment["AFD_RUNTIME_DIR"] = str(_runtime_dir())
    environment["AFD_START_CWD"] = os.getcwd()
    return environment


def _spawn_worker(session_id: str, arguments: Sequence[str]) -> Tuple[int, Optional[str]]:
    log_path = _log_path(session_id)
    try:
        stream = log_path.open("ab")
    except OSError as exc:
        raise contracts.CaptureFailed("cannot open the background capture log: %s" % exc)
    try:
        try:
            child = subprocess.Popen(
                _worker_command(session_id, arguments),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                env=_worker_environment(),
                start_new_session=True,
                cwd=str(_package_root()),
            )
        except OSError as exc:
            raise contracts.CaptureFailed("cannot start the background capture: %s" % exc)
    finally:
        stream.close()
    try:
        os.chmod(str(log_path), 0o600)
    except OSError:
        pass
    pid = int(child.pid)
    started = _process_start_time(pid)
    if started is None:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        raise contracts.CaptureFailed("cannot identify the background capture process")
    return pid, started


# --- state ----------------------------------------------------------------------------------

def _load_state() -> Optional[Dict[str, Any]]:
    return _read_json(_state_path())


def _new_state(
    session_id: str,
    arguments: Sequence[str],
    pid: int,
    start: Optional[str],
    result_path: Path,
    log_path: Path,
) -> Dict[str, Any]:
    return {
        "schema": 1,
        "session_id": session_id,
        "pid": pid,
        "start": start or "0",
        "started_at": time.time(),
        "arguments": list(arguments),
        "result": str(result_path),
        "log": str(log_path),
    }


# --- output ---------------------------------------------------------------------------------

def _emit_json(value: Mapping[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _emit_start(state: Mapping[str, Any], repaired: bool, ready: bool, json_output: bool) -> None:
    pid, _ = _state_identity(state)
    session_id = _state_session_id(state)
    if json_output:
        payload: Dict[str, Any] = {
            "state": "active",
            "ready": ready,
            "pid": pid,
            "session_id": session_id,
            "started_at": state.get("started_at"),
            "result_path": state.get("result"),
            "log_path": state.get("log"),
            "repaired": repaired,
        }
        _emit_json(payload)
    else:
        print("%s (pid %d)" % ("recording" if ready else "starting", pid))


def _warnings(result: Mapping[str, Any]) -> List[str]:
    value = result.get("warnings")
    return [str(item) for item in value] if isinstance(value, list) else []


def _outcome(result: Mapping[str, Any]) -> Tuple[bool, int, str]:
    """(succeeded, exit code, message) of a worker result."""
    try:
        exit_code = int(result.get("exit_code", 0))
    except (TypeError, ValueError):
        exit_code = int(contracts.Exit.FAILURE)
    succeeded = str(result.get("status", "ok")) == "ok" and exit_code == 0
    if succeeded:
        return True, int(contracts.Exit.OK), ""
    return False, exit_code or int(contracts.Exit.FAILURE), str(
        result.get("message") or "background capture failed"
    )


def _output_paths(result: Mapping[str, Any]) -> List[str]:
    outputs = result.get("outputs")
    if not isinstance(outputs, list):
        return []
    paths: List[str] = []
    for output in outputs:
        if isinstance(output, Mapping) and output.get("path"):
            paths.append(str(output["path"]))
    return paths


def _result_for_session(path: Path, session_id: str) -> Optional[Dict[str, Any]]:
    result = _read_json(path)
    if result is None:
        return None
    recorded = result.get("session_id")
    if recorded is not None and recorded != session_id:
        return None
    return result


def _orphaned_master(state: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The master a dead worker left behind, when it recorded anything."""
    session_id = _state_session_id(state) if state is not None else ""
    if not session_id:
        return None
    try:
        recorded = _ready_path(session_id).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    try:
        return recorded if recorded and os.path.getsize(recorded) > 0 else None
    except OSError:
        return None


def _report_repaired(
    state: Optional[Mapping[str, Any]],
    json_output: bool,
    warnings: Sequence[str] = (),
) -> int:
    payload: Dict[str, Any] = {
        "state": "inactive",
        "repaired": True,
        "status": "ok",
        "exit_code": int(contracts.Exit.OK),
        "message": "repaired",
        "outputs": [],
        "warnings": list(warnings),
    }
    master = _orphaned_master(state)
    if master:
        payload["master_path"] = master
    if state is not None:
        session_id = _state_session_id(state)
        pid, _ = _state_identity(state)
        if session_id:
            payload["session_id"] = session_id
        if pid:
            payload["pid"] = pid
    _notify("afd", "repaired audio routing")
    if json_output:
        _emit_json(payload)
    else:
        print("repaired")
        for warning in warnings:
            print("afd: warning: %s" % warning, file=sys.stderr)
        if master:
            print("afd: the capture that was running is unfinished; its lossless master is kept: "
                  "afd trim %s -o OUT turns it into a file" % master, file=sys.stderr)
    return int(contracts.Exit.OK)


def _report_result(
    result: Mapping[str, Any],
    result_path: Path,
    state: Mapping[str, Any],
    json_output: bool,
) -> int:
    _remove(_state_path())
    succeeded, exit_code, message = _outcome(result)

    payload: Dict[str, Any] = dict(result)
    payload["status"] = "ok" if succeeded else "error"
    payload["exit_code"] = exit_code
    payload["state"] = "inactive"
    payload["repaired"] = False
    payload["result_path"] = str(result_path)
    session_id = _state_session_id(state)
    pid, _ = _state_identity(state)
    payload.setdefault("session_id", session_id)
    payload.setdefault("pid", pid)
    payload.setdefault("outputs", [])

    if succeeded:
        if json_output:
            _emit_json(payload)
        else:
            for warning in _warnings(result):
                print("afd: warning: %s" % warning, file=sys.stderr)
            for path in _output_paths(result):
                print(path)
        return int(contracts.Exit.OK)

    payload["message"] = message
    if json_output:
        _emit_json(payload)
    else:
        print("afd: %s" % message, file=sys.stderr)
    return exit_code


def _report_timeout(state: Mapping[str, Any], json_output: bool) -> int:
    session_id = _state_session_id(state)
    pid, _ = _state_identity(state)
    message = "background capture did not stop within %.0f seconds" % _STOP_TIMEOUT_S
    payload: Dict[str, Any] = {
        "state": "active",
        "repaired": False,
        "status": "error",
        "exit_code": int(contracts.Exit.FAILURE),
        "message": message,
        "outputs": [],
        "session_id": session_id,
        "pid": pid,
    }
    _notify("afd", message)
    if json_output:
        _emit_json(payload)
    else:
        print("afd: %s" % message, file=sys.stderr)
    return int(contracts.Exit.FAILURE)


# --- start / stop / toggle ------------------------------------------------------------------

def _prepare_start() -> bool:
    """Return whether stale leftovers were repaired; raise Busy if a capture is running."""
    state = _load_state()
    if state is not None:
        if _state_alive(state):
            pid, _ = _state_identity(state)
            raise contracts.Busy("a background capture is already running (pid %d)" % pid)
        _repair_server()
        _remove(_state_path())
        return True
    if _state_path().exists():
        # A truncated or otherwise unreadable state file can only be a dead session.
        _repair_server()
        _remove(_state_path())
        return True
    if _capture_running():
        raise contracts.Busy("another afd capture is running")
    server_state = _server_state()
    if server_state == "stale":
        _repair_server()
        return True
    if server_state == "active":
        raise contracts.Busy("another afd capture is active")
    return False


def _forget_finished_sessions() -> None:
    """Drop the results, logs and markers of earlier sessions; only the newest is of use."""
    directory = _runtime_dir()
    for pattern in _SESSION_FILE_PATTERNS:
        for path in directory.glob(pattern):
            _remove(path)


def _await_startup(state: Mapping[str, Any], session_id: str, result_path: Path) -> str:
    """ready: tap open · finished: result written · died: no result · pending: still starting."""
    deadline = time.monotonic() + _START_GRACE_S
    while True:
        if _ready_path(session_id).exists():
            return "ready"
        if _result_for_session(result_path, session_id) is not None:
            return "finished"
        if not _state_alive(state):
            return "finished" if _result_for_session(result_path, session_id) is not None else "died"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "pending"
        time.sleep(min(_POLL_INTERVAL_S, remaining))


def _start_new(arguments: Sequence[str], json_output: bool, repaired: bool) -> int:
    session_id = uuid.uuid4().hex
    result_path = _result_path(session_id)
    log_path = _log_path(session_id)
    _forget_finished_sessions()
    pid, start = _spawn_worker(session_id, arguments)
    state = _new_state(session_id, arguments, pid, start, result_path, log_path)
    try:
        _write_json(_state_path(), state)
    except OSError as exc:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        _remove(_state_path())
        raise contracts.CaptureFailed("cannot record the background session: %s" % exc)

    outcome = _await_startup(state, session_id, result_path)
    if outcome == "died":
        _repair_server()
        _remove(_state_path())
        raise contracts.CaptureFailed(
            "the background capture exited while starting; see %s" % log_path
        )
    if outcome == "finished":
        result = _result_for_session(result_path, session_id) or {}
        succeeded, exit_code, message = _outcome(result)
        if not succeeded:
            _remove(_state_path())
            error = contracts.AfdError(message)
            error.exit_code = exit_code  # type: ignore[assignment]
            raise error
    else:
        _notify("afd", "recording in the background")
    _emit_start(state, repaired, outcome != "pending", json_output)
    return int(contracts.Exit.OK)


def _wait_for_result(
    result_path: Path,
    session_id: str,
    state: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + _STOP_TIMEOUT_S
    while True:
        result = _result_for_session(result_path, session_id)
        if result is not None:
            return result
        if not _state_alive(state):
            return _result_for_session(result_path, session_id)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(_POLL_INTERVAL_S, remaining))


def _stop_locked(json_output: bool) -> int:
    state = _load_state()
    if state is None:
        if not _state_path().exists():
            if _capture_running():
                raise contracts.Busy("a foreground afd capture is running; stop it with Ctrl-C")
            server_state = _server_state()
            if server_state == "inactive":
                raise contracts.NotActive("no background capture is running")
            if server_state == "active":
                raise contracts.Busy("another afd capture is active")
            return _report_repaired(None, json_output, _repair_server())
        warnings = _repair_server()
        _remove(_state_path())
        return _report_repaired(None, json_output, warnings)

    session_id = _state_session_id(state)
    pid, start = _state_identity(state)
    if not session_id or pid <= 0:
        warnings = _repair_server()
        _remove(_state_path())
        return _report_repaired(state, json_output, warnings)

    result_path = _state_result_path(state, session_id)
    result = _result_for_session(result_path, session_id)
    if result is not None:
        return _report_result(result, result_path, state, json_output)

    if _state_alive(state):
        _signal_worker(pid, start)
        result = _wait_for_result(result_path, session_id, state)
        if result is not None:
            return _report_result(result, result_path, state, json_output)
        if _state_alive(state):
            return _report_timeout(state, json_output)

    warnings = _repair_server()
    _remove(_state_path())
    return _report_repaired(state, json_output, warnings)


def start(arguments: Sequence[str], json_output: bool = False) -> int:
    """Start the capture described by the foreground `record` arguments in the background."""
    with _transition_lock():
        repaired = _prepare_start()
        return _start_new(list(arguments), json_output, repaired)


def stop(json_output: bool = False) -> int:
    """Ask the background worker to finish; repair the server when its session is gone."""
    with _transition_lock():
        return _stop_locked(json_output)


def toggle(arguments: Sequence[str], json_output: bool = False) -> int:
    """Stop the active background capture, or repair stale leftovers and start one."""
    with _transition_lock():
        state = _load_state()
        if state is not None and _state_alive(state):
            return _stop_locked(json_output)
        repaired = _prepare_start()
        return _start_new(list(arguments), json_output, repaired)


def status(json_output: bool = False) -> int:
    """Report active, inactive or stale without changing anything."""
    state = _load_state()
    session_id = ""
    pid: Optional[int] = None
    if state is not None:
        session_id = _state_session_id(state)
        state_pid, _ = _state_identity(state)
        pid = state_pid or None
        name = "active" if _state_alive(state) else "stale"
    elif _state_path().exists():
        name = "stale"
    elif _capture_running():
        name = "active"
    else:
        name = _server_state()

    payload: Dict[str, Any] = {"state": name, "pid": pid}
    if session_id:
        payload["session_id"] = session_id
    if state is not None:
        started_at = state.get("started_at")
        if isinstance(started_at, (int, float)):
            payload["started_at"] = started_at
        result_path = state.get("result")
        if isinstance(result_path, str) and result_path:
            payload["result_path"] = result_path

    if json_output:
        _emit_json(payload)
    else:
        print(name)
    return int(contracts.Exit.OK if name == "active" else contracts.Exit.NOT_ACTIVE)


# --- worker ---------------------------------------------------------------------------------

def _clear_state_for(session_id: str) -> None:
    state = _load_state()
    if state is not None and _state_session_id(state) == session_id:
        _remove(_state_path())


def _announce(result: Mapping[str, Any]) -> None:
    succeeded, _, message = _outcome(result)
    if not succeeded:
        _notify("afd", message)
        return
    paths = _output_paths(result)
    if len(paths) == 1:
        _notify("afd", "saved %s" % paths[0])
    elif paths:
        _notify("afd", "saved %d files" % len(paths))
    else:
        _notify("afd", "capture finished")


def worker(
    session_id: str,
    arguments: Sequence[str],
    execute: Callable[[Sequence[str], Callable[[Path], None]], Mapping[str, Any]],
) -> int:
    """Run one background capture and record its summary for `stop`.

    `execute(arguments, on_open)` runs the capture and calls `on_open` with the path of its
    master once the tap is open.
    """
    deadline = time.monotonic() + _WORKER_START_TIMEOUT_S
    while True:
        state = _load_state()
        if state is not None and _state_session_id(state) == session_id:
            break
        if time.monotonic() >= deadline:
            print("afd: background session was not registered; refusing to capture", file=sys.stderr)
            return int(contracts.Exit.FAILURE)
        time.sleep(_POLL_INTERVAL_S)
    result_path = _state_result_path(state, session_id)
    ready_path = _ready_path(session_id)

    def ready(master: Optional[Path] = None) -> None:
        # Names the master, so that a stop after this worker was killed can say where the
        # unfinished capture is.
        ready_path.write_text(str(master) if master is not None else "", encoding="utf-8")

    started_at = time.time()
    summary: Dict[str, Any] = {}
    status = "ok"
    exit_code = int(contracts.Exit.OK)
    message = ""
    try:
        start_cwd = os.environ.get("AFD_START_CWD")
        if start_cwd:
            os.chdir(start_cwd)
        value = execute(arguments, ready)
        if not isinstance(value, Mapping):
            raise TypeError(
                "capture callback returned %s, not a summary mapping" % type(value).__name__
            )
        summary = dict(value)
    except contracts.AfdError as exc:
        status = "error"
        exit_code = int(exc.exit_code) or int(contracts.Exit.FAILURE)
        message = str(exc) or type(exc).__name__
    except Exception as exc:
        status = "error"
        exit_code = int(contracts.Exit.FAILURE)
        message = "%s: %s" % (type(exc).__name__, exc)
        if "-v" in arguments or "--verbose" in arguments:
            traceback.print_exc()

    result: Dict[str, Any] = dict(summary)
    result.setdefault("outputs", [])
    result.update(
        {
            "schema": 1,
            "session_id": session_id,
            "status": status,
            "exit_code": exit_code,
            "message": message,
            "started_at": started_at,
            "finished_at": time.time(),
        }
    )
    _write_json(result_path, result)
    _remove(ready_path)
    _clear_state_for(session_id)
    _announce(result)
    return exit_code
