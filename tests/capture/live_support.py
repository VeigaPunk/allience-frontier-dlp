"""Helpers for the live capture tests (``AFD_LIVE=1`` only).

Importing this module has no side effect: it touches neither the audio server nor
the file system until a helper is called.  Everything here talks to the server
through ``pactl`` and only ever creates, plays into and unloads null sinks whose
names start with ``afd_t_capture_live_``.
"""
from __future__ import annotations

import array
import atexit
import contextlib
import itertools
import json
import math
import operator
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from unittest import mock

from afd import capture
from afd.contracts import CaptureRequest, SampleSpec, tool
from afd.formats import ff_to_pulse_map, layout_channels

LIVE = os.environ.get("AFD_LIVE") == "1"

REPO_ROOT = Path(__file__).resolve().parents[2]
SINK_PREFIX = "afd_t_capture_live_"
CLIENT_NAME = "afd-capture-live"
STREAM_PREFIX = "afd-capture-live-"

# One tone per channel, in the layout's channel order.  Integer frequencies over
# a whole second are orthogonal, so one second of samples needs no window.
FREQS = (317, 547, 859, 1237, 1777, 2411, 3133, 3971)

# Commands that a live capture may start.  Only these count as recorder children.
PRODUCER_COMMS = ("parec", "pw-record", "pw-cat")
RECORDER_COMMS = ("ffmpeg",)
PLAYER_COMMS = ("pacat",)


# -- server plumbing -------------------------------------------------------------------------


def scratch_base() -> Path:
    """Directory in which a test class creates its private scratch directory."""
    override = os.environ.get("AFD_TEST_SCRATCH")
    root = Path(override) if override else Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    return root


def tag_for(layout: str) -> str:
    """File- and sink-name-safe tag for a layout name."""
    return re.sub(r"[^a-z0-9]+", "_", layout.lower()).strip("_")


def pactl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run ``pactl``.  Raises RuntimeError on a non-zero exit unless check=False."""
    result = subprocess.run(
        (tool("pactl"),) + args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            "pactl %s failed (%d): %s"
            % (" ".join(args), result.returncode, (result.stderr or result.stdout).strip())
        )
    return result


def _rows(*args: str) -> List[List[str]]:
    return [line.split("\t") for line in pactl(*args).stdout.splitlines() if line.strip()]


def sink_index(name: str) -> Optional[str]:
    """Server index of a sink, from ``pactl list short sinks``."""
    for row in _rows("list", "short", "sinks"):
        if len(row) > 1 and row[1] == name:
            return row[0]
    return None


def _sink_input_sinks() -> Iterable[str]:
    return [row[1] for row in _rows("list", "short", "sink-inputs") if len(row) > 1]


# Every loaded null sink, so a crashed test run still unloads its modules.
_REGISTRY: List["NullSink"] = []
_COUNTER = itertools.count(1)


def _drain_registry() -> None:
    for sink in list(_REGISTRY):
        try:
            sink.unload()
        except Exception:
            pass


atexit.register(_drain_registry)


class NullSink:
    """A private null sink with exactly the channels of one ffmpeg layout.

    `layout` is a layout name or an explicit order such as "FL+FR+BL+BR+FC+LFE".
    """

    def __init__(self, case_or_class: object, layout: str, rate: int = 48000) -> None:
        self.case = case_or_class
        self.layout = layout
        self.channels = layout_channels(layout)
        self.rate = int(rate)
        self.name = "%s%s_%d_%d" % (SINK_PREFIX, tag_for(layout), os.getpid(), next(_COUNTER))
        self.monitor = self.name + ".monitor"
        self.spec = SampleSpec("float32le", self.rate, len(self.channels))
        self._module: Optional[int] = None
        channel_map = ",".join(ff_to_pulse_map(self.channels))
        result = pactl(
            "load-module",
            "module-null-sink",
            "sink_name=" + self.name,
            "rate=%d" % self.rate,
            "channels=%d" % len(self.channels),
            "channel_map=" + channel_map,
            "format=float32le",
            "sink_properties=device.description=" + self.name,
        )
        text = result.stdout.strip()
        try:
            self._module = int(text)
        except ValueError as exc:
            raise RuntimeError("pactl load-module printed %r, not a module index" % text) from exc
        _REGISTRY.append(self)
        if isinstance(case_or_class, type):
            case_or_class.addClassCleanup(self.unload)
        else:
            case_or_class.addCleanup(self.unload)  # type: ignore[attr-defined]
        try:
            # Own sink only: full volume, unmuted, so the monitor carries the player as played.
            pactl("set-sink-volume", self.name, "65536")
            pactl("set-sink-mute", self.name, "0")
        except Exception:
            self.unload()
            raise

    def unload(self) -> None:
        """Idempotent: unloads the module once, ignores an already-unloaded one."""
        module, self._module = self._module, None
        try:
            _REGISTRY.remove(self)
        except ValueError:
            pass
        if module is None:
            return
        pactl("unload-module", str(module), check=False)


class Player:
    """A raw ``pacat`` playback into one private null sink."""

    def __init__(self, sink: NullSink, raw_path: Path) -> None:
        self.sink = sink
        self.raw_path = Path(raw_path)
        channels = sink.channels
        self.process: Optional[subprocess.Popen] = subprocess.Popen(
            (
                tool("pacat"),
                "--playback",
                "--raw",
                "--device=" + sink.name,
                "--format=float32le",
                "--rate=%d" % sink.rate,
                "--channels=%d" % len(channels),
                "--channel-map=" + ",".join(ff_to_pulse_map(channels)),
                "--volume=65536",
                "--client-name=" + CLIENT_NAME,
                "--stream-name=%s%d" % (STREAM_PREFIX, os.getpid()),
                "--latency-msec=50",
                "--no-remix",
                "--no-remap",
                # A disappearing null sink must destroy this stream instead of
                # re-routing the operator's player to a hardware sink.
                "--property=node.dont-fallback=true",
                "--property=node.dont-reconnect=true",
                str(self.raw_path),
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if isinstance(sink.case, type):
            sink.case.addClassCleanup(self.stop)
        else:
            sink.case.addCleanup(self.stop)  # type: ignore[attr-defined]

    def wait_playing(self, timeout: float = 5.0) -> None:
        """Block until a sink-input plays on this sink, then give it 0.3 s."""
        index = sink_index(self.sink.name)
        if index is None:
            raise RuntimeError("null sink %s has no server index" % self.sink.name)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if index in _sink_input_sinks():
                time.sleep(0.3)
                return
            process = self.process
            if process is not None and process.poll() is not None:
                raise RuntimeError(
                    "pacat exited (%s) before its stream appeared on %s"
                    % (process.returncode, self.sink.name)
                )
            time.sleep(0.05)
        raise RuntimeError(
            "no playback stream appeared on %s within %.1f s" % (self.sink.name, timeout)
        )

    def stop(self) -> None:
        """Terminate, wait two seconds, then kill; safe to call more than once."""
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()


# -- signals ---------------------------------------------------------------------------------


def _run(argv: Sequence[str], what: str) -> bytes:
    result = subprocess.run(
        tuple(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "%s failed (%d): %s"
            % (what, result.returncode, result.stderr.decode("utf-8", "replace").strip())
        )
    return result.stdout


def tone_file(
    path: Path, layout: str, seconds: float, rate: int = 48000, amplitude: float = 0.25
) -> Path:
    """One sine per channel, channel i at FREQS[i]; raw interleaved float32."""
    channels = layout_channels(layout)
    if len(channels) > len(FREQS):
        raise ValueError("layout %s has more channels than tones" % layout)
    expressions = "|".join(
        "%s*sin(2*PI*%d*t)" % (amplitude, FREQS[index]) for index in range(len(channels))
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # No -ac and no layout: aevalsrc makes one output channel per expression and
    # the raw file keeps that order.
    _run(
        (
            tool("ffmpeg"), "-v", "error", "-y", "-f", "lavfi",
            "-i", "aevalsrc=%s:sample_rate=%d:duration=%s" % (expressions, rate, seconds),
            "-c:a", "pcm_f32le", "-f", "f32le", str(path),
        ),
        "ffmpeg tone_file",
    )
    return path


def noise_file(
    path: Path, channels: int, seconds: float, rate: int = 48000, seed: int = 20261214
) -> Path:
    """Independent white noise per channel, raw interleaved float32."""
    channels = int(channels)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    chain = []
    inputs = []
    for index in range(channels):
        label = "n%d" % index
        chain.append(
            "anoisesrc=sample_rate=%d:duration=%s:seed=%d:amplitude=0.5[%s]"
            % (rate, seconds, seed + index, label)
        )
        inputs.append("[%s]" % label)
    chain.append("%samerge=inputs=%d[out]" % ("".join(inputs), channels))
    _run(
        (
            tool("ffmpeg"), "-v", "error", "-y",
            "-filter_complex", ";".join(chain), "-map", "[out]",
            "-c:a", "pcm_f32le", "-f", "f32le", str(path),
        ),
        "ffmpeg noise_file",
    )
    expected = int(round(seconds * rate)) * channels * 4
    actual = path.stat().st_size
    if actual != expected:
        raise RuntimeError(
            "noise_file wrote %d bytes, expected %d (%d frames of %d channels)"
            % (actual, expected, int(round(seconds * rate)), channels)
        )
    return path


def decode_f32(master: Path) -> bytes:
    """Decode any master with ffmpeg to raw interleaved float32 bytes."""
    data = _run(
        (tool("ffmpeg"), "-v", "error", "-i", str(master), "-c:a", "pcm_f32le", "-f", "f32le", "-"),
        "ffmpeg decode",
    )
    if len(data) % 4:
        raise RuntimeError("decoded %d bytes, not a whole number of float32 samples" % len(data))
    return data


def samples_of(master: Path) -> array.array:
    samples = array.array("f")
    samples.frombytes(decode_f32(master))
    return samples


def probe_stream(master: Path) -> Dict[str, object]:
    """The first audio stream of a master as reported by ffprobe."""
    stdout = _run(
        (
            tool("ffprobe"), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_fmt,sample_rate,channels,channel_layout",
            "-of", "json", str(master),
        ),
        "ffprobe probe_stream",
    )
    streams = json.loads(stdout.decode("utf-8")).get("streams") or []
    if not streams:
        raise RuntimeError("ffprobe found no audio stream in %s" % master)
    return streams[0]


_TABLES: Dict[Tuple[int, int, int], Tuple[Tuple[float, ...], Tuple[float, ...]]] = {}


def _tables(freq: int, rate: int, frames: int) -> Tuple[Tuple[float, ...], Tuple[float, ...]]:
    key = (int(freq), int(rate), int(frames))
    table = _TABLES.get(key)
    if table is None:
        step = 2.0 * math.pi * key[0] / key[1]
        table = (
            tuple(math.cos(step * index) for index in range(key[2])),
            tuple(math.sin(step * index) for index in range(key[2])),
        )
        _TABLES[key] = table
    return table


def tone_levels(
    samples: array.array, channels: int, rate: int, start_frame: int, frames: Optional[int] = None
) -> List[List[float]]:
    """Amplitude of every tone frequency on every channel over one exact window.

    Returns ``levels[channel][tone]``.  ``samples`` is interleaved float32;
    ``channel c`` plays ``FREQS[c]`` so the diagonal is the program signal.
    """
    channels = int(channels)
    frames = int(rate) if frames is None else int(frames)
    if channels > len(FREQS):
        raise ValueError("no tone frequency for channel %d" % (channels - 1))
    start_frame = int(start_frame)
    needed = (start_frame + frames) * channels
    if len(samples) < needed:
        raise ValueError(
            "capture has %d samples, need %d for frames %d..%d"
            % (len(samples), needed, start_frame, start_frame + frames)
        )
    levels: List[List[float]] = []
    for channel in range(channels):
        xs = samples[start_frame * channels + channel:(start_frame + frames) * channels:channels]
        row: List[float] = []
        for tone in range(channels):
            cosine, sine = _tables(FREQS[tone], rate, frames)
            real = sum(map(operator.mul, xs, cosine))
            imaginary = sum(map(operator.mul, xs, sine))
            row.append(2.0 / frames * math.hypot(real, imaginary))
        levels.append(row)
    return levels


# -- processes -------------------------------------------------------------------------------


def _stat_fields(pid: int) -> Optional[List[str]]:
    try:
        text = Path("/proc", str(pid), "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    right = text.rfind(")")
    if right < 0:
        return None
    return text[right + 2:].split()


def process_state(pid: int) -> Optional[str]:
    fields = _stat_fields(pid)
    return fields[0] if fields else None


def process_alive(pid: int) -> bool:
    state = process_state(pid)
    return state is not None and state != "Z"


def children_of(pid: int) -> List[Tuple[int, str]]:
    """``(pid, comm)`` of every process whose parent is ``pid``."""
    found: List[Tuple[int, str]] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            text = Path("/proc", entry, "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        left = text.find("(")
        right = text.rfind(")")
        if left < 0 or right < 0:
            continue
        comm = text[left + 1:right]
        fields = text[right + 2:].split()
        if len(fields) >= 2 and int(fields[1]) == pid:
            found.append((int(entry), comm))
    return found


def wait_until(predicate: object, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():  # type: ignore[operator]
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def kill_process(process: Optional[subprocess.Popen]) -> None:
    """SIGKILL and reap a helper process; safe for an already-dead one."""
    if process is None:
        return
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def kill_pids(pids: Iterable[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# -- test plumbing ---------------------------------------------------------------------------


_BACKENDS: Optional[Tuple[str, ...]] = None


def backends() -> Tuple[str, ...]:
    """Every backend to force: ``auto`` first, then each probed backend."""
    global _BACKENDS
    if _BACKENDS is None:
        probed = tuple(capture.probe().backends)
        names = ["auto"]
        for name in ("ffmpeg-pulse", "parec", "pw-record"):
            if name in probed:
                names.append(name)
        _BACKENDS = tuple(names)
    return _BACKENDS


def request(
    source: str,
    channels: Sequence[str],
    spec: SampleSpec,
    master: Path,
    backend: str = "auto",
    **options: object
) -> CaptureRequest:
    return CaptureRequest(
        source=source,
        spec=spec,
        channels=tuple(channels),
        master_path=Path(master),
        backend=backend,
        **options  # type: ignore[arg-type]
    )


class Call:
    """One blocking ``capture.record`` call running in a thread."""

    def __init__(
        self,
        capture_request: CaptureRequest,
        stop: Optional[threading.Event] = None,
        on_progress: Optional[object] = None,
    ) -> None:
        self.request = capture_request
        self.stop = stop if stop is not None else threading.Event()
        self.on_progress = on_progress
        self.result = None
        self.error: Optional[BaseException] = None
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.thread = threading.Thread(target=self._body, name="afd-live-record", daemon=True)

    def _body(self) -> None:
        try:
            self.result = capture.record(self.request, self.stop, self.on_progress)  # type: ignore[arg-type]
        except BaseException as exc:  # reported by the test, never swallowed
            self.error = exc
        finally:
            self.finished = time.monotonic()

    def start(self) -> "Call":
        self.started = time.monotonic()
        self.thread.start()
        return self

    def finish(self, timeout: float) -> bool:
        self.thread.join(timeout)
        return not self.thread.is_alive()

    def wait(self, timeout: float) -> object:
        if not self.finish(timeout):
            raise AssertionError("capture.record did not return within %.1f s" % timeout)
        if self.error is not None:
            raise self.error
        return self.result

    @property
    def elapsed(self) -> Optional[float]:
        if self.started is None or self.finished is None:
            return None
        return self.finished - self.started


@unittest.skipUnless(LIVE, "set AFD_LIVE=1 to run the live capture tests")
class LiveCase(unittest.TestCase):
    """One scratch directory per class; the afd environment is patched per test."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.scratch = Path(tempfile.mkdtemp(prefix="afd-capture-live-", dir=str(scratch_base())))
        cls.runtime = cls.scratch / "runtime"
        cls.runtime.mkdir(parents=True, exist_ok=True)
        cls.backends = backends()
        cls.probed = cls.backends[1:]

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(str(cls.scratch), ignore_errors=True)

    def master(self, name: str) -> Path:
        return self.scratch / (name + ".caf")

    @contextlib.contextmanager
    def environment(self, sink: NullSink):
        values = {"AFD_SINK_NAME": sink.name, "AFD_RUNTIME_DIR": str(self.runtime)}
        with mock.patch.dict(os.environ, values):
            yield
