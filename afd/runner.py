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

# Raw elementary streams: nothing in them can hold a tag.
UNTAGGED_CODECS = ("eac3", "ac3")

# Modes whose capture sink is created before the program's shape is known. Without a pinned
# layout that sink is wider than most programs, so the master carries channels nothing played.
_WIDE_SINK_MODES = ("system", "exec")

_CAPTURE_LOCK_NAME = "cli-capture.lock"

# The master of a capture: CAF, named so that someone who finds it after a crash knows what
# it is and when it was recorded.
_MASTER_NAME = "afd-master-%s-%s.caf"

# `afd run` starts its program once the recorder reports progress, or after this long.
_RECORDER_READY_TIMEOUT_S = 5.0

# `afd run` records silence before it starts its program and after the program exited. Each
# has to be longer than the shortest silence trimming removes (`min_silence_s`), by this
# much, or it would stay in the file as if it were program. The silence after the program also
# lets what the program handed to the server just before it exited arrive.
_EDGE_MARGIN_S = 0.15

# Categories Python itself hides from end users by default.
_DEVELOPER_WARNINGS = (DeprecationWarning, PendingDeprecationWarning, ImportWarning, ResourceWarning)


class CaptureAborted(AfdError):
    """The user ended the capture without wanting its file: a stop before recording began, or
    a second SIGINT."""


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
    mono_program: bool = False          # `select` counts a mono stream as both front channels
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


def master_path(requested: Optional[str], codec: str) -> Path:
    """Where the lossless master of a capture is recorded: next to its output.

    Uncompressed surround runs to gigabytes per hour, which the output's file system is
    expected to hold and the runtime directory, kept in memory on most systems, is not.
    """
    target = _requested_file(requested, codec)
    if target is not None:
        directory = target.parent
    elif requested:
        directory = Path(requested).expanduser().absolute()
    else:
        directory = Path.cwd()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UsageError("cannot create the output directory %s: %s" % (directory, exc.strerror or exc))
    if not os.access(str(directory), os.W_OK | os.X_OK):
        raise UsageError("cannot write to the output directory %s" % directory)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return directory / (_MASTER_NAME % (stamp, uuid.uuid4().hex[:6]))


def kept_master(master: Path) -> str:
    return "its lossless master is kept: afd trim %s -o OUT turns it into a file" % master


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


def _played_channels(stream: Stream) -> Tuple[str, ...]:
    """The channels of the capture sink a stream's audio lands on."""
    # A mono stream is played on both front channels, not on the centre it is labelled with.
    if tuple(stream.channel_map) == ("mono",):
        return ("FL", "FR")
    return tuple(stream.channels)


def has_mono_program(streams: Sequence[Stream]) -> bool:
    return any(tuple(stream.channel_map) == ("mono",) for stream in streams)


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
    used = {channel for stream in streams for channel in _played_channels(stream)}
    if not used < set(master_channels):
        return None
    return formats.layout_name([channel for channel in master_channels if channel in used])


def _check_select(select: Optional[str], channels: Sequence[str]) -> None:
    """Refuse a `--select` the capture cannot satisfy while nothing is recorded yet."""
    if select:
        missing = [name for name in formats.layout_channels(select) if name not in channels]
        if missing:
            raise UsageError("cannot select %s from a %s capture: it has no %s channel" % (
                select, formats.layout_name(channels), ", ".join(missing)))


# --- signals and the `run` child -------------------------------------------------------------

@contextmanager
def _clean_signal_handlers(stop: threading.Event, phase: List[str]) -> Iterator[None]:
    """What SIGINT, SIGTERM and SIGHUP do in each phase of a capture.

    opening    nothing is recorded yet: give up at once, also out of a wait for the target.
    recording  the first signal asks the recorder to finish; a second SIGINT aborts.
    closing    routing is being restored: never interrupted.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    interrupts = [0]
    previous: Dict[int, Any] = {}

    def handler(signum: int, frame: Any) -> None:
        stop.set()
        if phase[0] == "opening":
            raise CaptureAborted("stopped before the capture started; nothing was recorded")
        if phase[0] == "recording" and signum == signal.SIGINT:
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
    # PULSE_SINK routes a client of the PulseAudio protocol; PIPEWIRE_NODE routes one that
    # talks to PipeWire directly (mpv, SDL, the PipeWire ALSA plugin), which ignores the former.
    env["PULSE_SINK"] = sink_name
    env["PIPEWIRE_NODE"] = sink_name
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
    recorder is attached to the sink is lost. `edge_s` of silence is recorded before it starts
    and after it exited. The thread that starts it also waits for it, because Linux sends the
    parent-death signal when the starting thread ends, not the process.
    """

    def __init__(self, argv: Sequence[str], sink_name: str, stop: threading.Event, edge_s: float) -> None:
        if not sink_name:
            raise CaptureFailed("exec tap did not provide a capture sink")
        self.status: Optional[int] = None
        self.error: Optional[AfdError] = None
        self.recording = threading.Event()
        self._edge_s = edge_s
        self._finished = threading.Event()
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
        self._finished.wait(self._edge_s)
        with self._guard:
            if self._cancelled:
                return
            try:
                self._child = _start_command(self._argv, self._sink_name)
            except AfdError as exc:
                self.error = exc
        if self._child is not None:
            self.status = self._child.wait()
            self._finished.wait(self._edge_s)
        self._stop.set()

    def finish(self) -> None:
        """Stop the program if it still runs; never let it start after this."""
        with self._guard:
            self._cancelled = True
            child = self._child
        self._finished.set()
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
    on_open: Optional[Callable[[Path], None]] = None,
    warn: Optional[Callable[[str], None]] = None,
) -> CaptureSummary:
    """Run open_tap -> record -> Tap.close() -> process and keep the master on any failure.

    `on_open` is called with the master's path once the tap is open, before recording
    starts. `warn` receives every warning as soon as it is known; all of them are also
    returned in the summary.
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
    master = master_path(options.output, options.post.codec)
    result: Optional[CaptureResult] = None
    streams: Tuple[Stream, ...] = ()
    tap_warnings: Tuple[str, ...] = ()
    restore = RestoreReport()
    phase = ["opening"]
    try:
        try:
            with capture_lock(), _clean_signal_handlers(stop_event, phase):
                try:
                    tap = server_package.open_tap(options.tap)
                    phase[0] = "recording"
                    for message in tap.warnings:
                        note(message)
                    _check_select(options.post.select, tap.channels)
                    if on_open is not None:
                        on_open(master)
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
                        edge = _EDGE_MARGIN_S + (options.post.min_silence_s if options.post.trim else 0.0)
                        program = _Command(command, tap.sink_name or "", stop_event, edge)

                        def progress(item: Any) -> None:
                            program.recording.set()
                            if on_progress is not None:
                                on_progress(item)

                    result = capture_package.record(request, stop_event, on_progress=progress)
                finally:
                    phase[0] = "closing"
                    try:
                        if program is not None:
                            program.finish()
                    finally:
                        if tap is not None:
                            restore = tap.close()
                            # Complete only now: the tap keeps finding streams and
                            # collecting warnings until it is closed.
                            streams = tuple(tap.streams())
                            tap_warnings = tuple(tap.warnings)
        except CaptureAborted as exc:
            if master.exists():
                raise CaptureAborted("capture aborted; %s" % kept_master(master))
            raise exc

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
        for message in itertools.chain(tap_warnings, restore.warnings):
            note(message)
        if master.exists():
            note("the capture was not finished; %s" % kept_master(master))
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
        mono_program=bool(select) and not options.post.select and has_mono_program(streams),
        warnings=tuple(seen),
    )
