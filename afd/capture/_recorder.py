"""Blocking recorder lifecycle: start, metering, stop policy and child teardown."""
from __future__ import annotations

import fcntl
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple

from afd.contracts import (
    CaptureFailed,
    CaptureRequest,
    CaptureResult,
    MissingDependency,
    Progress,
    SampleSpec,
    tool,
)
from afd.formats import SAMPLE_FORMATS, ff_to_pulse_map, layout_name

from . import _caf, _toolchain
from ._command import CommandPlan, build_plan
from ._toolchain import BACKENDS, Inspection

try:
    import ctypes
except ImportError:                    # a Python built without libffi
    ctypes = None                      # type: ignore[assignment]

_FRAME = re.compile(r"^frame:\d+\s+pts:(-?\d+)\s")
_PEAK = re.compile(r"^lavfi\.astats\.Overall\.Peak_level=(\S+)$")
_SAMPLES = re.compile(r"^lavfi\.astats\.Overall\.Number_of_samples=(\d+(?:\.\d+)?)$")
_WARNING_WORDS = ("overrun", "overflow", "underrun", "discontinu", "non-monoton", "device suspended")
# parec --verbose names the device its stream was connected or moved to.
_CONNECTED = re.compile(r"^(?:Connected|Stream moved) to device (\S+) \(")
_SOURCE_GONE = re.compile(
    r"connection (?:failure|terminated)|entity killed|no such entity|target not found",
    re.IGNORECASE,
)
# parec --verbose rewrites a time/latency status line ten times a second.
_STATUS_LINE = "Time: "

_SOURCE_POLL_S = 0.5
_PROGRESS_S = 1.0
# How long a recorder may overrun `duration_s` before it is stopped by hand.
_DURATION_GRACE_S = 5.0
# How long the recorder gets to finish by itself after its producer ended.
_EOF_GRACE_S = 3.0
_PATIENCE_S = 3.0
_STALL_WINDOW = 30
_STALL_S = 0.25
_F_SETPIPE_SZ = getattr(fcntl, "F_SETPIPE_SZ", 1031)
_PIPE_BYTES = 1 << 20
_PR_SET_PDEATHSIG = 1


class _Meter:
    """Levels and timing of the capture, fed by the recorder's meter lines."""

    def __init__(self, rate: int, threshold_db: float, is_float: bool) -> None:
        self.rate = rate
        self.threshold_db = threshold_db
        self.is_float = is_float
        self.samples = 0
        self.heard_audio = False
        self.silent_for_s = 0.0
        self.started_at: Optional[float] = None
        self.peak_db = -math.inf
        self.warnings: List[str] = []
        self._audible_end = 0
        self._pts: Optional[int] = None
        self._peak: Optional[float] = None
        self._next_pts: Optional[int] = None
        self._origin = 0.0
        self._lags: Deque[float] = deque(maxlen=_STALL_WINDOW)
        self._lag_floor: Optional[float] = None

    def line(self, line: str) -> bool:
        """Consume one recorder output line; False when it is not a meter line."""
        match = _FRAME.match(line)
        if match:
            self._pts = int(match.group(1))
            self._peak = None
            return True
        match = _PEAK.match(line)
        if match:
            try:
                self._peak = float(match.group(1))
            except ValueError:
                self._peak = -math.inf
            return True
        match = _SAMPLES.match(line)
        if match:
            if self._pts is not None and self._peak is not None:
                self._frame(self._pts, self._peak, int(float(match.group(1))))
            self._pts = None
            return True
        return False

    def _frame(self, pts: int, peak: float, samples: int) -> None:
        if samples <= 0:
            return
        end = pts + samples
        end_s = end / float(self.rate)
        now = time.monotonic()
        if self.started_at is None:
            # The first meter frame arrives when its last sample was captured.
            self.started_at = time.time() - end_s
            self._origin = now - end_s
        if self._next_pts is not None and pts != self._next_pts:
            self.warnings.append(
                "timestamp discontinuity: expected sample %d, got %d" % (self._next_pts, pts)
            )
        self._next_pts = end
        self.samples += samples
        self._watch_lag(now - self._origin - end_s, end_s)

        if math.isnan(peak):
            peak = -math.inf
        self.peak_db = max(self.peak_db, peak)
        if peak >= self.threshold_db:
            self.heard_audio = True
            self._audible_end = end
            self.silent_for_s = 0.0
        elif self.heard_audio:
            self.silent_for_s = (end - self._audible_end) / float(self.rate)

    def _watch_lag(self, lag: float, position_s: float) -> None:
        # Sample timestamps are counted, so lost audio leaves no gap in them. It shows as
        # the capture falling behind the clock for good: the smallest lag of a whole window
        # of frames steps up. Late delivery that catches up again does not.
        self._lags.append(lag)
        if len(self._lags) < _STALL_WINDOW:
            return
        floor = min(self._lags)
        if self._lag_floor is not None and floor - self._lag_floor > _STALL_S:
            self.warnings.append(
                "capture fell %.2f s behind real time around %.1f s: samples may be missing"
                % (floor - self._lag_floor, position_s)
            )
        self._lag_floor = floor

    @property
    def duration_s(self) -> float:
        return self.samples / float(self.rate)


class _Output:
    """Reads what the children print: meter lines, warnings, error tails, the log."""

    def __init__(
        self, meter: _Meter, source: str, log_path: Optional[Path], command: Sequence[str]
    ) -> None:
        self.meter = meter
        self.source = source
        self.wake = threading.Event()
        self.tails: Dict[str, Deque[str]] = {
            "recorder": deque(maxlen=20),
            "producer": deque(maxlen=20),
        }
        self.warnings: List[str] = []
        self.moved = False
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()
        self._log = None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log = log_path.open("a", encoding="utf-8", errors="replace")
            self._write("$ " + " ".join(command))

    def _write(self, line: str) -> None:
        with self._lock:
            if self._log is not None:
                self._log.write(line + "\n")
                self._log.flush()

    def follow(self, name: str, stream) -> None:
        thread = threading.Thread(
            target=self._read, args=(name, stream), name="afd-%s-output" % name, daemon=True,
        )
        self._threads.append(thread)
        thread.start()

    def _read(self, name: str, stream) -> None:
        try:
            for raw in stream:
                line = raw.rstrip("\r\n")
                if name == "recorder" and self.meter.line(line):
                    self.wake.set()
                    continue
                if not line.strip() or line.startswith(_STATUS_LINE):
                    continue
                self._write(line)
                self.tails[name].append(line)
                lowered = line.lower()
                connected = _CONNECTED.match(line) if name == "producer" else None
                if connected:
                    # The server may attach or move the stream to another device than the
                    # one asked for; what it delivers from there is not the program.
                    if _is_name(self.source) and connected.group(1) != self.source:
                        self.moved = True
                elif any(word in lowered for word in _WARNING_WORDS):
                    self.warnings.append(line.strip())
                self.wake.set()
        except (OSError, ValueError):
            pass
        finally:
            self.wake.set()

    def join(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    def close(self) -> None:
        with self._lock:
            if self._log is not None:
                self._log.close()
                self._log = None

    def lines(self) -> List[str]:
        return list(self.tails["producer"]) + list(self.tails["recorder"])

    def error_text(self, backend: str) -> str:
        useful = list(self.tails["producer"])[-8:] + list(self.tails["recorder"])[-12:]
        return "%s recorder failed%s" % (backend, ": " + "\n".join(useful) if useful else "")


def _is_name(source: str) -> bool:
    """False for an index or an alias such as @DEFAULT_MONITOR@, which no listing shows."""
    return not (source.isdigit() or source.startswith("@"))


def _source_state(source: str, pactl: Optional[str]) -> str:
    """present | absent | unknown (no pactl, an alias, or the server did not answer)."""
    if pactl is None or not _is_name(source):
        return "unknown"
    try:
        result = subprocess.run(
            (pactl, "list", "short", "sources"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2 and fields[1] == source:
            return "present"
    return "absent"


def _die_with_parent() -> Optional[Callable[[], None]]:
    """A pre-exec hook that makes a child receive SIGTERM when this process dies.

    The children would otherwise outlive a killed afd and keep recording. ffmpeg and the
    producers finish on SIGTERM, and the master left behind stays readable.
    """
    if ctypes is None:
        return None
    try:
        prctl = ctypes.CDLL(None).prctl
    except (OSError, AttributeError):
        return None
    parent = os.getpid()
    sigterm = ctypes.c_ulong(int(signal.SIGTERM))

    def arm() -> None:
        prctl(_PR_SET_PDEATHSIG, sigterm)
        if os.getppid() != parent:
            os.kill(os.getpid(), signal.SIGTERM)

    return arm


def _wait(process: subprocess.Popen, timeout: float) -> bool:
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def _end(process: Optional[subprocess.Popen], steps: Sequence[Tuple[Optional[int], float]]) -> bool:
    """Make a child exit and reap it. Each step sends a signal (None: just wait) and gives the
    child that many seconds to finish; SIGKILL follows the last one. True when it was killed."""
    if process is None:
        return False
    for signal_number, patience in steps:
        if process.poll() is not None:
            return False
        if signal_number is not None:
            try:
                process.send_signal(signal_number)
            except ProcessLookupError:
                pass
        if _wait(process, patience):
            return False
    if process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait()
        return True
    return False


class _Capture:
    def __init__(
        self,
        request: CaptureRequest,
        spec: SampleSpec,
        channels: Tuple[str, ...],
        plan: CommandPlan,
        pactl: Optional[str],
    ) -> None:
        self.request = request
        self.spec = spec
        self.channels = channels
        self.plan = plan
        self.pactl = pactl
        self.header = _caf.header(spec.format, spec.rate, channels)
        self.meter = _Meter(
            spec.rate, request.silence_threshold_db, SAMPLE_FORMATS[spec.format].is_float
        )
        self.output = _Output(self.meter, request.source, request.log_path, plan.display_command)
        self.recorder: Optional[subprocess.Popen] = None
        self.producer: Optional[subprocess.Popen] = None
        self.launched_at = time.time()
        self.warnings: List[str] = []
        self.killed = False
        self.master_created = False

    # -- lifecycle ----------------------------------------------------------------------------

    def run(self, stop: threading.Event, on_progress) -> CaptureResult:
        finished = False
        try:
            self._start()
            reason = self._watch(stop, on_progress)
            self._stop_children()
            self.output.join(2.0)
            frames = _caf.finalize(self.request.master_path)
            finished = True
            return self._result(reason, frames)
        finally:
            self._stop_children()
            self.output.join(2.0)
            for process in (self.recorder, self.producer):
                if process is not None and process.stderr is not None:
                    process.stderr.close()
            self.output.close()
            if self.master_created and not finished:
                self._abandon_master()

    def _start(self) -> None:
        master = self.request.master_path
        environment = dict(os.environ)
        environment.update(self.plan.environment)
        options = dict(
            stderr=subprocess.PIPE,
            universal_newlines=True,
            errors="replace",
            bufsize=1,
            env=environment,
            # Signals a terminal sends to afd's process group must not reach the children:
            # the capture ends when record() ends it, in an order that loses nothing.
            start_new_session=True,
            preexec_fn=_die_with_parent(),
        )
        descriptors: List[int] = []
        try:
            try:
                master.parent.mkdir(parents=True, exist_ok=True)
                master_fd = os.open(
                    str(master), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o644
                )
                descriptors.append(master_fd)
                self.master_created = True
                os.write(master_fd, self.header)
            except OSError as exc:
                raise CaptureFailed("cannot write the master %s: %s" % (master, exc)) from exc
            recorder_input = subprocess.DEVNULL
            if self.plan.producer is not None:
                read_end, write_end = os.pipe()
                descriptors.extend((read_end, write_end))
                try:
                    # Room for the recorder to stall on a slow disk without the producer,
                    # and then the server, running over.
                    fcntl.fcntl(write_end, _F_SETPIPE_SZ, _PIPE_BYTES)
                except OSError:
                    pass
                self.producer = self._spawn(
                    self.plan.producer, stdin=subprocess.DEVNULL, stdout=write_end, **options
                )
                recorder_input = read_end
            self.recorder = self._spawn(
                self.plan.recorder, stdin=recorder_input, stdout=master_fd, **options
            )
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        self.output.follow("recorder", self.recorder.stderr)
        if self.producer is not None:
            self.output.follow("producer", self.producer.stderr)

    def _spawn(self, argv: Sequence[str], **options) -> subprocess.Popen:
        try:
            return subprocess.Popen(tuple(argv), **options)
        except FileNotFoundError as exc:
            raise MissingDependency("cannot start %s: %s" % (argv[0], exc)) from exc
        except OSError as exc:
            raise CaptureFailed("cannot start %s: %s" % (argv[0], exc)) from exc

    def _watch(self, stop: threading.Event, on_progress) -> str:
        request = self.request
        meter = self.meter
        started = time.monotonic()
        deadline = None if request.duration_s is None else started + request.duration_s + _DURATION_GRACE_S
        next_poll = started + _SOURCE_POLL_S
        next_progress: Optional[float] = None
        producer_ended: Optional[float] = None
        while True:
            now = time.monotonic()
            if stop.is_set():
                return "stop-event"
            if (request.stop_after_silence_s is not None and meter.heard_audio
                    and meter.silent_for_s >= request.stop_after_silence_s):
                return "silence"
            if self.recorder.poll() is not None:
                return self._classify_exit()
            if self.output.moved:
                if self._frames():
                    return "source-gone"
                raise CaptureFailed(
                    "the server connected the capture to another device than %s" % request.source
                )
            if self.producer is not None and self.producer.poll() is not None:
                # The recorder reads the pipe to its end and finishes by itself.
                if producer_ended is None:
                    producer_ended = now
                elif now - producer_ended > _EOF_GRACE_S:
                    return self._classify_exit()
            if now >= next_poll:
                if _source_state(request.source, self.pactl) == "absent":
                    return "source-gone"
                next_poll = time.monotonic() + _SOURCE_POLL_S
            if deadline is not None and now >= deadline:
                self.warnings.append(
                    "the source delivered only %.2f s of audio in %.1f s"
                    % (self._frames() / float(self.spec.rate), now - started)
                )
                return "duration"
            if on_progress is not None and meter.samples and (
                    next_progress is None or now >= next_progress):
                # The first call tells the caller that audio is arriving.
                on_progress(Progress(meter.duration_s, meter.heard_audio, meter.silent_for_s))
                next_progress = now + _PROGRESS_S
            self.output.wake.wait(0.05)
            self.output.wake.clear()

    def _classify_exit(self) -> str:
        """Why the recorder or its producer ended without being asked to."""
        self.output.join(1.0)
        request = self.request
        status = self.recorder.poll()
        frames = self._frames()
        if (request.duration_s is not None and status == 0
                and frames + 1 >= int(request.duration_s * self.spec.rate)):
            return "duration"
        if frames > 0:
            state = _source_state(request.source, self.pactl)
            if (state == "absent" or self.output.moved
                    or (state == "unknown" and self.pactl is not None and _is_name(request.source))
                    or any(_SOURCE_GONE.search(line) for line in self.output.lines())):
                return "source-gone"
        raise CaptureFailed(self.output.error_text(self.plan.backend))

    def _stop_children(self) -> None:
        if self.producer is not None:
            # With its producer gone the recorder reaches the end of its input, writes
            # everything it was given and exits; it is signalled only if that fails.
            _end(self.producer, ((signal.SIGTERM, 1.0),))
            killed = _end(self.recorder, ((None, _PATIENCE_S), (signal.SIGINT, _PATIENCE_S)))
        else:
            killed = _end(
                self.recorder, ((signal.SIGINT, _PATIENCE_S), (signal.SIGTERM, _PATIENCE_S))
            )
        if killed:
            self.killed = True
            self.warnings.append(
                "the recorder did not finish in time and was killed; the last buffer may be missing"
            )

    def _frames(self) -> int:
        try:
            size = self.request.master_path.stat().st_size
        except OSError:
            return 0
        frame_bytes = self.spec.channels * _caf.sample_bytes(self.spec.format)
        return max(0, size - len(self.header)) // frame_bytes

    def _abandon_master(self) -> None:
        """Close a master whose capture failed; one that holds no audio is removed."""
        path = self.request.master_path
        try:
            if _caf.finalize(path) == 0:
                path.unlink()
        except (OSError, ValueError):
            pass

    def _result(self, reason: str, frames: int) -> CaptureResult:
        meter = self.meter
        warnings = self.output.warnings + meter.warnings + self.warnings
        status = self.recorder.returncode
        # 255 is ffmpeg's status after a signal it handled.
        if status not in (0, 255) and reason != "source-gone" and not self.killed:
            tail = self.output.tails["recorder"]
            warnings.append(
                "the recorder exited with status %s%s" % (status, ": " + tail[-1] if tail else "")
            )
        if meter.peak_db > 0.0 and meter.is_float:
            warnings.append(
                "the signal exceeds full scale by %.2f dB; integer output formats will clip it"
                % meter.peak_db
            )
        elif meter.peak_db >= 0.0 and not meter.is_float:
            warnings.append("the signal reaches full scale: it may have been clipped before capture")
        if not frames:
            warnings.append("no audio was captured")
        return CaptureResult(
            master_path=self.request.master_path,
            backend=self.plan.backend,
            spec=self.spec,
            channels=self.channels,
            started_at=meter.started_at if meter.started_at is not None else self.launched_at,
            duration_s=frames / float(self.spec.rate),
            stop_reason=reason,
            command=self.plan.display_command,
            warnings=tuple(dict.fromkeys(warnings)),
        )


def _validate(request: CaptureRequest) -> None:
    spec = request.spec
    if not request.source:
        raise ValueError("a capture source is required")
    if spec.format not in SAMPLE_FORMATS:
        raise ValueError("unknown sample format: %s" % spec.format)
    if spec.rate <= 0 or spec.channels <= 0:
        raise ValueError("sample rate and channel count must be positive")
    if len(request.channels) != spec.channels:
        raise ValueError("channel names do not match the sample specification")
    if len(set(request.channels)) != len(request.channels):
        raise ValueError("duplicate channel in %s" % "+".join(request.channels))
    _caf.native_order(request.channels)
    if request.backend != "auto" and request.backend not in BACKENDS:
        raise ValueError("unknown capture backend: %s" % request.backend)
    if request.duration_s is not None and request.duration_s <= 0:
        raise ValueError("duration_s must be positive")
    if request.stop_after_silence_s is not None and request.stop_after_silence_s <= 0:
        raise ValueError("stop_after_silence_s must be positive")


def _refusal(backend: str, spec: SampleSpec, channels: Sequence[str]) -> Optional[str]:
    """Why `backend` cannot capture this format and these channels untouched, if it cannot."""
    if backend == "ffmpeg-pulse" and not _toolchain.pulse_input_is_faithful(channels):
        granted = _toolchain.pulse_default_map(spec.channels)
        return (
            "ffmpeg's pulse input cannot name its channels; for %d channels it is given %s, "
            "so the server would remix %s (%s)"
            % (spec.channels, ",".join(granted) if granted else "another map",
               layout_name(channels), ",".join(ff_to_pulse_map(channels)))
        )
    if backend == "pw-record" and spec.format == "s24le":
        return "pw-record cannot request packed 24-bit samples"
    return None


def select_backend(
    requested: str, spec: SampleSpec, channels: Sequence[str], inspection: Inspection
) -> str:
    installed = inspection.toolchain.backends
    layout = layout_name(channels)
    if requested == "auto":
        for backend in installed:
            if _refusal(backend, spec, channels) is None:
                return backend
        if not installed:
            raise MissingDependency(
                "no capture backend is installed: afd needs parec, pw-record or an ffmpeg "
                "with the pulse input device"
            )
        raise MissingDependency(
            "no installed capture backend can record %s %s unchanged (%s); install parec"
            % (spec.format, layout, "; ".join(
                str(_refusal(backend, spec, channels)) for backend in installed))
        )
    if requested not in installed:
        raise MissingDependency("capture backend is not installed: %s" % requested)
    refusal = _refusal(requested, spec, channels)
    if refusal is not None:
        raise CaptureFailed("%s; use the auto, parec or pw-record backend" % refusal)
    return requested


def record(
    request: CaptureRequest,
    stop: threading.Event,
    on_progress: Optional[Callable[[Progress], None]] = None,
) -> CaptureResult:
    _validate(request)
    inspection = _toolchain.inspect()
    # The master always holds the channels in FFmpeg's native order and the server hands them
    # over by name, so every reader labels them right whatever order the source uses.
    channels = _caf.native_order(request.channels)
    # Pulse's s24-32le keeps 24 bits in the low end of a 32-bit word, which no PCM codec
    # describes; the same 24 bits are requested as s32le, at their true level.
    sample_format = "s32le" if request.spec.format == "s24-32le" else request.spec.format
    spec = SampleSpec(sample_format, request.spec.rate, request.spec.channels)
    backend = select_backend(request.backend, spec, channels, inspection)
    plan = build_plan(
        backend,
        inspection.ffmpeg_path,
        request.source,
        spec,
        channels,
        duration_s=request.duration_s,
        producer_executable=inspection.producers.get(backend),
        inherited_pulse_properties=os.environ.get("PULSE_PROP"),
    )
    pactl = shutil.which(tool("pactl"))
    if _source_state(request.source, pactl) == "absent":
        raise CaptureFailed("capture source does not exist: %s" % request.source)
    return _Capture(request, spec, channels, plan, pactl).run(stop, on_progress)
