"""Capture orchestration shared by foreground, exec and background commands."""
from __future__ import annotations

import ctypes
import dataclasses
import datetime
import errno
import fcntl
import itertools
import os
import re
import shutil
import signal
import subprocess
import threading
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import formats
from .contracts import (
    AfdError,
    Busy,
    CaptureFailed,
    CaptureRequest,
    CaptureResult,
    Output,
    PostOptions,
    RestoreReport,
    Stream,
    TapRequest,
    UsageError,
    runtime_dir,
)


CODEC_SUFFIXES = {
    "flac": ".flac",
    "wav": ".wav",
    "wavpack": ".wv",
    "alac": ".m4a",
    "opus": ".opus",
    "aac": ".m4a",
    "eac3": ".eac3",
    "ac3": ".ac3",
}

# Modes whose capture sink is created before the program's shape is known. Without a pinned
# layout that sink is wider than most programs, so the master carries channels nothing played.
_WIDE_SINK_MODES = ("system", "exec")

_CAPTURE_LOCK_NAME = "cli-capture.lock"

# The recorder writes its master as CAF whatever the name says; the name says so too, because
# an unfinished capture is recovered from this file by hand (`afd trim master-….caf`).
_MASTER_NAME = "master-%s.caf"

# `afd run` starts its program once the recorder reports progress, or after this long.
_RECORDER_READY_TIMEOUT_S = 5.0

# Categories Python itself hides from end users by default.
_DEVELOPER_WARNINGS = (DeprecationWarning, PendingDeprecationWarning, ImportWarning, ResourceWarning)


class CaptureAborted(AfdError):
    """A second SIGINT requested an abort without post-processing."""


@dataclass(frozen=True)
class RunOptions:
    tap: TapRequest
    backend: str
    duration_s: Optional[float]
    stop_after_silence_s: Optional[float]
    post: PostOptions
    silence_threshold_db: float
    output: Optional[str] = None
    keep_master: bool = False


@dataclass(frozen=True)
class CaptureSummary:
    outputs: Tuple[Output, ...]
    capture: CaptureResult
    source: Mapping[str, Any]
    master_path: Path
    master_kept: bool
    command_exit_status: Optional[int] = None
    restore: RestoreReport = RestoreReport()
    select: Optional[str] = None        # layout handed to post-processing as PostOptions.select
    warnings: Tuple[str, ...] = ()      # tap, recorder, restore and post-processing, in that order

    @property
    def declared_layout(self) -> str:
        return formats.layout_name(self.capture.channels)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "outputs": [output_dict(output) for output in self.outputs],
            "capture": _capture_context(self.capture),
            "source": dict(self.source),
            "restore": dataclasses.asdict(self.restore),
            "select": self.select,
            "warnings": list(self.warnings),
            "master_path": str(self.master_path),
            "master_kept": self.master_kept,
            "command_exit_status": self.command_exit_status,
        }


def output_dict(output: Output) -> Dict[str, Any]:
    value = dataclasses.asdict(output)
    value["path"] = str(output.path)
    value["manifest_path"] = str(output.manifest_path) if output.manifest_path else None
    return value


# --- one capture at a time ------------------------------------------------------------------

@contextmanager
def capture_lock() -> Iterator[None]:
    """Hold the capture lock of this runtime directory; `Busy` when another capture has it.

    The kernel drops a flock when its holder dies, so a killed capture never leaves the lock
    behind, and the descriptor is close-on-exec, so neither the recorder nor the program
    started by `afd run` can keep it alive.
    """
    descriptor = os.open(str(runtime_dir() / _CAPTURE_LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise Busy("another afd capture is running")
            raise
        yield
    finally:
        os.close(descriptor)


def capture_running() -> bool:
    """Whether a live afd process is between `open_tap` and `Tap.close()` right now."""
    try:
        with capture_lock():
            return False
    except Busy:
        return True


# --- warnings -------------------------------------------------------------------------------

def one_line(message: Any) -> str:
    return " ".join(str(message).split())


@contextmanager
def plain_warnings(sink: Callable[[str], None]) -> Iterator[None]:
    """Hand Python warnings raised inside the block to `sink` as one-line messages."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            yield
        finally:
            for item in caught:
                if not issubclass(item.category, _DEVELOPER_WARNINGS):
                    sink(one_line(item.message))


# --- output naming --------------------------------------------------------------------------

def safe_name(value: str) -> str:
    """Make an app/media title suitable for a filename without shell escaping."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(" .-_")
    cleaned = re.sub(r"-+", "-", cleaned)
    return cleaned[:100].rstrip(" .-_") or "afd"


def default_output_path(
    streams: Sequence[Stream],
    started_at: float,
    codec: str,
    directory: Optional[Path] = None,
) -> Path:
    parts: List[str] = []
    if streams:
        first = streams[0]
        for part in (first.app_name, first.media_name):
            if part and part not in parts:
                parts.append(part)
    if not parts:
        parts = ["afd"]
    stamp = datetime.datetime.fromtimestamp(started_at).strftime("%Y%m%d-%H%M%S")
    name = safe_name("-".join(parts + [stamp])) + CODEC_SUFFIXES[codec]
    return (Path.cwd() if directory is None else directory) / name


def _requested_file(requested: Optional[str], codec: str) -> Optional[Path]:
    """The file `-o` names, or None when it names a directory or was not given."""
    if not requested:
        return None
    candidate = Path(requested).expanduser()
    if candidate.is_dir() or requested.endswith(os.sep):
        return None
    if not candidate.suffix:
        candidate = candidate.with_name(candidate.name + CODEC_SUFFIXES[codec])
    return candidate.absolute()


def _taken(candidate: Path, split: bool) -> Optional[Path]:
    """An existing file that writing `candidate` (and its manifest) would replace."""
    if split:
        if not candidate.parent.is_dir():
            return None
        numbered = re.compile(
            re.escape(candidate.stem) + r"-[0-9]{2,}" + re.escape(candidate.suffix) + r"(\.json)?"
        )
        for path in sorted(candidate.parent.iterdir()):
            if numbered.fullmatch(path.name):
                return path
        return None
    for path in (candidate, candidate.with_name(candidate.name + ".json")):
        if path.exists():
            return path
    return None


def check_requested_output(requested: Optional[str], codec: str, split: bool) -> None:
    """Refuse an `-o FILE` that exists, before anything is captured."""
    candidate = _requested_file(requested, codec)
    if candidate is not None:
        taken = _taken(candidate, split)
        if taken is not None:
            raise UsageError("refusing to overwrite existing file: %s" % taken)


def choose_output_path(
    requested: Optional[str],
    streams: Sequence[Stream],
    started_at: float,
    codec: str,
    split: bool,
    input_path: Optional[Path] = None,
) -> Path:
    """Resolve `-o` to a destination that replaces nothing.

    A name the user chose is refused when it exists. A name afd generates for a capture gets
    a numeric suffix instead, because refusing it would strand a finished recording.
    """
    generated = False
    candidate = _requested_file(requested, codec)
    if candidate is None:
        if requested:
            candidate = default_output_path(streams, started_at, codec, Path(requested).expanduser())
            generated = True
        elif input_path is not None:
            candidate = input_path.with_name(input_path.stem + "-trimmed" + CODEC_SUFFIXES[codec])
        else:
            candidate = default_output_path(streams, started_at, codec)
            generated = True
        candidate = candidate.absolute()
    taken = _taken(candidate, split)
    if taken is not None:
        if not generated:
            raise UsageError("refusing to overwrite existing file: %s" % taken)
        for number in itertools.count(2):
            numbered = candidate.with_name("%s-%d%s" % (candidate.stem, number, candidate.suffix))
            if _taken(numbered, split) is None:
                candidate = numbered
                break
    candidate.parent.mkdir(parents=True, exist_ok=True)
    return candidate


# --- manifest context -----------------------------------------------------------------------

def _source_context(
    request: TapRequest,
    tap: Any,
    streams: Sequence[Stream],
    tap_warnings: Sequence[str],
) -> Dict[str, Any]:
    return {
        "mode": request.mode,
        "sink": request.sink,
        "selectors": list(request.selectors),
        "layout": tap.channels and formats.layout_name(tap.channels) or "unknown",
        "listen": request.listen,
        "follow": request.follow,
        "streams": [dataclasses.asdict(stream) for stream in streams],
        "warnings": list(tap_warnings),
    }


def _capture_context(result: CaptureResult) -> Dict[str, Any]:
    value = dataclasses.asdict(result)
    value["master_path"] = str(result.master_path)
    value["layout"] = formats.layout_name(result.channels)
    return value


def program_select(
    request: TapRequest,
    post: PostOptions,
    master_channels: Sequence[str],
    streams: Sequence[Stream],
) -> Optional[str]:
    """Layout of the channels the captured programs really have, when the master is wider.

    Only for a capture sink afd had to shape without knowing the program, and only when the
    user did not decide the channels: `--layout`, `--fold` and `--downmix` are such decisions.
    A stream whose channels are unknown, or that has a channel the master lacks, means the
    captured set cannot be named, so nothing is dropped.
    """
    if request.mode not in _WIDE_SINK_MODES or request.layout or post.fold or post.downmix:
        return None
    if not streams or any(not stream.channels for stream in streams):
        return None
    used = {channel for stream in streams for channel in stream.channels}
    if not used < set(master_channels):
        return None
    return formats.layout_name([channel for channel in master_channels if channel in used])


# --- signals and the `run` child -------------------------------------------------------------

@contextmanager
def _clean_signal_handlers(stop: threading.Event, finishing: List[bool]) -> Iterator[None]:
    """First signal requests a clean stop; a second SIGINT aborts promptly."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    interrupts = [0]
    previous: Dict[int, Any] = {}

    def handler(signum: int, frame: Any) -> None:
        stop.set()
        if finishing[0]:
            return
        if signum == signal.SIGINT:
            interrupts[0] += 1
            if interrupts[0] > 1:
                raise CaptureAborted("capture aborted by a second interrupt")

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    try:
        for signum in signals:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handler)
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


def _parent_death_signal(parent_pid: int) -> None:
    # Linux kills the direct child if afd itself is SIGKILLed. start_new_session
    # also gives cleanup a process group so subprocesses started by CMD are caught.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() != parent_pid:
        os.kill(os.getpid(), signal.SIGKILL)


def _start_command(command: Sequence[str], sink_name: str) -> subprocess.Popen:
    env = os.environ.copy()
    env["PULSE_SINK"] = sink_name
    parent_pid = os.getpid()

    def prepare_child() -> None:
        _parent_death_signal(parent_pid)

    try:
        return subprocess.Popen(
            list(command),
            env=env,
            start_new_session=True,
            preexec_fn=prepare_child,
        )
    except OSError as exc:
        raise CaptureFailed("cannot start command %s: %s" % (command[0], exc))


def _stop_command(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        child.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


class _Command:
    """The program `afd run` plays into the capture sink.

    It starts only when the recorder reports progress: whatever a program plays before the
    recorder is attached to the sink is lost. The thread that starts it also waits for it,
    because Linux sends the parent-death signal when the starting thread ends, not the process.
    """

    def __init__(self, argv: Sequence[str], sink_name: str, stop: threading.Event) -> None:
        if not sink_name:
            raise CaptureFailed("exec tap did not provide a capture sink")
        self.status: Optional[int] = None
        self.error: Optional[AfdError] = None
        self.recording = threading.Event()
        self._argv = list(argv)
        self._sink_name = sink_name
        self._stop = stop
        self._guard = threading.Lock()
        self._cancelled = False
        self._child: Optional[subprocess.Popen] = None
        self._thread = threading.Thread(target=self._run, name="afd-command", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        self.recording.wait(_RECORDER_READY_TIMEOUT_S)
        with self._guard:
            if self._cancelled:
                return
            try:
                self._child = _start_command(self._argv, self._sink_name)
            except AfdError as exc:
                self.error = exc
        if self._child is not None:
            self.status = self._child.wait()
        self._stop.set()

    def finish(self) -> None:
        """Stop the program if it still runs; never let it start after this."""
        with self._guard:
            self._cancelled = True
            child = self._child
        self.recording.set()
        if child is not None:
            _stop_command(child)
        self._thread.join(timeout=2.0)
        if child is not None and self.status is None and child.poll() is not None:
            self.status = child.returncode


# --- the capture ----------------------------------------------------------------------------

def run_capture(
    options: RunOptions,
    command: Optional[Sequence[str]] = None,
    stop: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[Any], None]] = None,
    on_open: Optional[Callable[[Any], None]] = None,
    warn: Optional[Callable[[str], None]] = None,
) -> CaptureSummary:
    """Run open_tap -> record -> Tap.close() -> process and keep the master on any failure.

    `on_open` is called once the tap is open, before recording starts. `warn` receives every
    warning as soon as it is known; all of them are also returned in the summary.
    """
    from . import capture as capture_package
    from . import post as post_package
    from . import server as server_package

    if command is not None:
        if not command:
            raise UsageError("run requires a command after --")
        if shutil.which(command[0]) is None:
            raise CaptureFailed("cannot start command %s: not found" % command[0])
    check_requested_output(options.output, options.post.codec, options.post.split)

    seen: List[str] = []

    def note(message: Any) -> None:
        text = one_line(message)
        if text and text not in seen:
            seen.append(text)
            if warn is not None:
                warn(text)

    stop_event = stop if stop is not None else threading.Event()
    tap = None
    program: Optional[_Command] = None
    master = runtime_dir() / (_MASTER_NAME % uuid.uuid4().hex)
    result: Optional[CaptureResult] = None
    streams: Tuple[Stream, ...] = ()
    tap_warnings: Tuple[str, ...] = ()
    restore = RestoreReport()
    finishing = [False]
    try:
        try:
            with capture_lock(), _clean_signal_handlers(stop_event, finishing):
                try:
                    tap = server_package.open_tap(options.tap)
                    for message in tap.warnings:
                        note(message)
                    if on_open is not None:
                        on_open(tap)
                    request = CaptureRequest(
                        source=tap.source,
                        spec=tap.spec,
                        channels=tap.channels,
                        master_path=master,
                        backend=options.backend,
                        duration_s=options.duration_s,
                        stop_after_silence_s=options.stop_after_silence_s,
                        silence_threshold_db=options.silence_threshold_db,
                    )
                    progress = on_progress
                    if command is not None:
                        program = _Command(command, tap.sink_name or "", stop_event)

                        def progress(item: Any) -> None:
                            program.recording.set()
                            if on_progress is not None:
                                on_progress(item)

                    result = capture_package.record(request, stop_event, on_progress=progress)
                    # Read while the tap is still open: closing it moves the streams away.
                    streams = tuple(tap.streams())
                    tap_warnings = tuple(tap.warnings)
                finally:
                    finishing[0] = True
                    try:
                        if program is not None:
                            program.finish()
                    finally:
                        if tap is not None:
                            restore = tap.close()
        except CaptureAborted:
            raise CaptureAborted("capture aborted; master kept at %s" % master)

        # Routing is restored from here on, whatever post-processing does.
        if program is not None and program.error is not None:
            raise program.error
        for message in itertools.chain(tap_warnings, result.warnings, restore.warnings):
            note(message)
        select = options.post.select or program_select(options.tap, options.post, result.channels, streams)
        post_options = options.post
        if select != post_options.select:
            post_options = dataclasses.replace(post_options, select=select)
        source = _source_context(options.tap, tap, streams, tap_warnings)
        context = {"source": source, "capture": _capture_context(result)}
        output = choose_output_path(
            options.output,
            streams,
            result.started_at,
            post_options.codec,
            post_options.split,
        )
        with plain_warnings(note):
            outputs = tuple(post_package.process(master, output, post_options, context))
    except CaptureAborted:
        raise
    except BaseException:
        if master.exists():
            note("the capture was not finished; its lossless master is kept at %s" % master)
        raise
    if not options.keep_master:
        try:
            master.unlink()
        except FileNotFoundError:
            pass
    return CaptureSummary(
        outputs=outputs,
        capture=result,
        source=source,
        master_path=master,
        master_kept=options.keep_master,
        command_exit_status=program.status if program is not None else None,
        restore=restore,
        select=select,
        warnings=tuple(seen),
    )
