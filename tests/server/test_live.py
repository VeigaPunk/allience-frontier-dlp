"""Live tests for afd.server against a real PulseAudio/PipeWire server.

They run only with ``AFD_LIVE=1`` and are skipped otherwise, so the hermetic suite
never needs an audio server.  By default they run on a PipeWire graph of their own
(see private_server.py): a routing bug under test then misplaces a tone onto a null
sink, never onto somebody's speakers.  ``AFD_LIVE_SERVER=session`` runs them on the
caller's own server instead.

Each test creates its own null sinks (``afd_t_server_live_*``), points
``AFD_SINK_NAME`` and ``AFD_RUNTIME_DIR`` at values of its own, starts ffmpeg lavfi
players into its own "speakers" sink, and captures the capture sink monitor with
``parec``.  No sink, stream or default the tests did not create is touched, and
every player and module is cleaned up on every exit path.

Channel fidelity is measured offline: one distinct sine tone per channel, one
tone per 0.5 s analysis window (an exact DFT bin at 48 kHz), Goertzel per
channel, per-tone amplitude and crosstalk.  Crosstalk must stay below -60 dB.

Run just these tests with::

    AFD_LIVE=1 python3 -m unittest tests.server.test_live -v
"""
from __future__ import annotations

import array
import importlib
import json
import math
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from afd import contracts, formats
from tests.scratch import scratch_root
from tests.server.private_server import SERVER_MODE, private_server

SCRATCH_ROOT = scratch_root("server-live")
RATE = 48000
AMPLITUDE = 0.2
PLAYER_SECONDS = 30.0
CAPTURE_SECONDS = 1.0
WINDOW_SECONDS = 0.5
SAMPLE_BYTES = 4                 # parec --format=float32le
LIVE = os.environ.get("AFD_LIVE") == "1"

# Every tone is a multiple of 100 Hz: over a 0.5 s window at 48 kHz it is an exact
# DFT bin, so Goertzel amplitudes of other tones do not leak into a channel.
TONES: Dict[str, Tuple[int, ...]] = {
    "stereo": (300, 500),
    "5.1": (300, 500, 700, 900, 1100, 1300),          # 5.1 back: FL FR FC LFE BL BR
    "7.1": (300, 500, 700, 900, 1100, 1300, 1500, 1700),  # FL FR FC LFE BL BR SL SR
}
FOLLOW_TONES = (400, 600)
# One tone per position, wherever a program puts that position in its own channel order.
CHANNEL_TONES: Dict[str, int] = {
    "FL": 300, "FR": 500, "FC": 700, "LFE": 900, "BL": 1100, "BR": 1300,
    "SL": 1500, "SR": 1700, "FLC": 1900, "FRC": 2100,
}
# Programs played one after another into a single capture sink of unknown-program shape.
PROGRAMS = ("stereo", "5.1", "5.1(side)", "quad", "7.1")
UPMIX_ENV = {"PULSE_PROP": "channelmix.upmix=true channelmix.upmix-method=psd"}


def _program_tones(layout: str) -> Tuple[int, ...]:
    return tuple(CHANNEL_TONES[name] for name in formats.layout_channels(layout))

_ENV_KEYS = ("AFD_SINK_NAME", "AFD_RUNTIME_DIR")
_OWNER_CODE = r'''
import dataclasses
import json
import os
import sys
import time
import traceback


def _write(path, text):
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def main():
    marker = sys.argv[1]
    selector = sys.argv[2]
    speakers = sys.argv[3]
    from afd.contracts import TapRequest
    import afd.server

    tap = afd.server.open_tap(TapRequest(
        mode="isolate", sink=speakers, selectors=(selector,), listen=True, wait_s=5.0))
    payload = {
        "source": tap.source,
        "sink_name": tap.sink_name,
        "spec": dataclasses.asdict(tap.spec),
        "channels": list(tap.channels),
        "streams": [stream.media_name for stream in tap.streams()],
    }
    _write(marker, json.dumps(payload))
    time.sleep(600.0)


try:
    main()
except BaseException:
    try:
        _write(sys.argv[1] + ".error", traceback.format_exc())
    finally:
        raise
'''


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _run(command: Sequence[str], timeout: float = 20.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, check=False)
    except FileNotFoundError:
        raise AssertionError("external tool not found: %s" % command[0])


def _module_rows(output: str) -> List[Tuple[int, str, str]]:
    # `pactl list short modules` prints multi-line arguments for built-in modules;
    # only header lines start with the module index.
    pattern = re.compile(r"^(\d+)\t([^\t]+)\t(.*)$")
    rows = []
    for line in output.splitlines():
        match = pattern.match(line)
        if match:
            rows.append((int(match.group(1)), match.group(2), match.group(3)))
    return rows


def _read_exact(stream: Any, count: int, deadline: float) -> bytes:
    chunks = []
    received = 0
    descriptor = stream.fileno()
    while received < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError("read %d of %d bytes before the deadline" % (received, count))
        ready, _, _ = select.select([descriptor], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(descriptor, min(65536, count - received))
        if not chunk:
            raise RuntimeError("source closed after %d of %d bytes" % (received, count))
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def _best_window(samples: Sequence[float], channels: int, frames: int) -> int:
    """Start frame of the loudest window across all channels."""
    total = len(samples) // channels
    if total < frames:
        raise AssertionError("captured %d frames, need at least %d" % (total, frames))
    stride = max(1, int(RATE * 0.05))
    step = 32
    best_start = 0
    best_energy = -1.0
    for start in range(0, total - frames + 1, stride):
        energy = 0.0
        index = start * channels
        end = index + frames * channels
        while index < end:
            for channel in range(channels):
                value = samples[index + channel]
                energy += value * value
            index += channels * step
        if energy > best_energy:
            best_energy = energy
            best_start = start
    return best_start


def _goertzel(samples: Sequence[float], channels: int, channel: int,
              start: int, frames: int, frequency: int) -> float:
    omega = 2.0 * math.pi * frequency / RATE
    coefficient = 2.0 * math.cos(omega)
    previous = 0.0
    previous2 = 0.0
    index = start * channels + channel
    for _ in range(frames):
        current = samples[index] + coefficient * previous - previous2
        previous2 = previous
        previous = current
        index += channels
    power = previous * previous + previous2 * previous2 - coefficient * previous * previous2
    return math.sqrt(max(power, 0.0))


def _tone_amplitude(samples: Sequence[float], channels: int, channel: int,
                    start: int, frames: int, frequency: int) -> float:
    return 2.0 * _goertzel(samples, channels, channel, start, frames, frequency) / frames


def _channel_rms(samples: Sequence[float], channels: int,
                 start: int, frames: int) -> List[float]:
    totals = [0.0] * channels
    index = start * channels
    for _ in range(frames):
        for channel in range(channels):
            value = samples[index + channel]
            totals[channel] += value * value
        index += channels
    return [math.sqrt(total / frames) for total in totals]


@unittest.skipUnless(LIVE, "live audio-server tests: set AFD_LIVE=1")
class LiveServerTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.server = importlib.import_module("afd.server")
        except ModuleNotFoundError as exc:
            if exc.name != "afd.server":
                raise
            raise unittest.SkipTest("afd.server is not importable yet: %s" % exc)
        cls.pactl = contracts.tool("pactl")
        cls.ffmpeg = contracts.tool("ffmpeg")
        cls.parec = contracts.tool("parec")
        cls._run_uids = set()
        missing = [name for name in (cls.pactl, cls.ffmpeg, cls.parec)
                   if shutil.which(name) is None]
        if missing:
            raise unittest.SkipTest("missing external tools: %s" % ", ".join(missing))
        if SERVER_MODE == "private":
            graph = private_server()
            graph.enter()
            cls.addClassCleanup(graph.leave)
        info = _run([cls.pactl, "info"])
        if info.returncode != 0:
            raise unittest.SkipTest("no audio server reachable through pactl: %s"
                                    % _text(info.stderr).strip())
        try:
            SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise unittest.SkipTest("scratch root %s is unusable: %s" % (SCRATCH_ROOT, exc))

    @classmethod
    def tearDownClass(cls) -> None:
        server = getattr(cls, "server", None)
        if server is None or not LIVE:
            return
        uids = getattr(cls, "_run_uids", set())
        modules = _module_rows(_text(_run([cls.pactl, "list", "short", "modules"]).stdout))
        leftovers = [row for row in modules
                     if any(uid in row[2] for uid in uids)]
        if leftovers:
            raise AssertionError("live tests left modules loaded: %r" % (leftovers,))
        sinks = _text(_run([cls.pactl, "list", "short", "sinks"]).stdout)
        leaked = [line for line in sinks.splitlines()
                  if any(uid in line for uid in uids)]
        if leaked:
            raise AssertionError("live tests left sinks behind: %r" % (leaked,))

    def setUp(self) -> None:
        self.uid = uuid.uuid4().hex[:10]
        self.__class__._run_uids.add(self.uid)
        self.capture_sink = "afd_t_server_live_cap_" + self.uid
        self.speakers = "afd_t_server_live_spk_" + self.uid
        self.media_prefix = "afd_live_" + self.uid + "_"
        self.scratch = Path(tempfile.mkdtemp(prefix="live_" + self.uid + "_",
                                             dir=str(SCRATCH_ROOT)))
        self.addCleanup(shutil.rmtree, str(self.scratch), True)
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["AFD_SINK_NAME"] = self.capture_sink
        os.environ["AFD_RUNTIME_DIR"] = str(self.scratch / "runtime")
        self.addCleanup(self._restore_env)
        self._player_logs: Dict[int, Any] = {}
        self._stream_names: Dict[int, str] = {}
        self._owner: Optional[subprocess.Popen] = None
        self._owner_marker: Optional[Path] = None
        self._owner_log: Optional[Path] = None
        self._layout = ""
        self._channels: Tuple[str, ...] = ()
        self._pulse_map: Tuple[str, ...] = ()
        self._tones: Tuple[int, ...] = ()
        self.baseline_default = ""

    # ------------------------------------------------------------------ setup

    def _prepare(self, layout: str) -> None:
        self._layout = layout
        self._channels = formats.layout_channels(layout)
        self._pulse_map = formats.ff_to_pulse_map(self._channels)
        self._tones = TONES[layout]
        self.assertEqual(formats.layout_name(self._channels), layout)
        self.assertEqual(len(self._channels), len(self._tones))
        self._load_null_sink(self.speakers, self._pulse_map)
        self.baseline_default = self._default_sink()
        self.addCleanup(self._cleanup_leftovers)

    def _load_null_sink(self, name: str, pulse_map: Sequence[str]) -> None:
        command = [self.pactl, "load-module", "module-null-sink",
                   "sink_name=" + name, "rate=%d" % RATE, "format=float32le",
                   "channel_map=" + ",".join(pulse_map),
                   "sink_properties=device.description=" + name]
        result = _run(command)
        if result.returncode != 0:
            self.fail("pactl load-module failed: %s" % _text(result.stderr).strip())
        # Module ids are server-global and can be recycled under concurrent test
        # runs; unload by the unique sink name and re-check before every unload.
        self.addCleanup(self._unload_matching, "sink_name=" + name)

    def _unload_matching(self, needle: str) -> None:
        """Unload only modules that still carry this unique name, consumers first."""
        rows = [row for row in self._modules() if needle in row[2]]
        consumers = [row for row in rows if row[1] != "module-null-sink"]
        sinks = [row for row in rows if row[1] == "module-null-sink"]
        for module_id, _name, _arguments in consumers + sinks:
            current = [row for row in self._modules() if row[0] == module_id]
            if not current or needle not in current[0][2]:
                continue
            _run([self.pactl, "unload-module", str(module_id)])

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _cleanup_leftovers(self) -> None:
        """Last-resort cleanup for a test that failed with a tap open."""
        try:
            if self._modules_mentioning(self.capture_sink) or self._capture_sink_has_streams():
                self.server.repair()
        except Exception:
            pass
        try:
            self._unload_matching(self.capture_sink)
        except Exception:
            pass

    # ------------------------------------------------------------- pactl views

    def _modules(self) -> List[Tuple[int, str, str]]:
        result = _run([self.pactl, "list", "short", "modules"])
        if result.returncode != 0:
            self.fail("pactl list modules failed: %s" % _text(result.stderr).strip())
        return _module_rows(_text(result.stdout))

    def _modules_mentioning(self, needle: str) -> List[Tuple[int, str, str]]:
        return [row for row in self._modules() if needle in row[2]]

    def _sinks(self) -> List[Dict[str, Any]]:
        result = _run([self.pactl, "-f", "json", "list", "sinks"])
        if result.returncode != 0:
            self.fail("pactl list sinks failed: %s" % _text(result.stderr).strip())
        return json.loads(_text(result.stdout))

    def _sink_inputs(self) -> List[Dict[str, Any]]:
        result = _run([self.pactl, "-f", "json", "list", "sink-inputs"])
        if result.returncode != 0:
            self.fail("pactl list sink-inputs failed: %s" % _text(result.stderr).strip())
        return json.loads(_text(result.stdout))

    def _sink_index(self, name: str) -> int:
        for sink in self._sinks():
            if sink.get("name") == name:
                return int(sink["index"])
        self.fail("sink %r does not exist" % name)

    def _default_sink(self) -> str:
        result = _run([self.pactl, "get-default-sink"])
        name = _text(result.stdout).strip()
        if result.returncode == 0 and name:
            return name
        info = _run([self.pactl, "info"])
        if info.returncode == 0:
            for line in _text(info.stdout).splitlines():
                if line.startswith("Default Sink:"):
                    return line.split(":", 1)[1].strip()
        self.fail("cannot read the default sink: %s" % _text(info.stderr).strip())

    def _stream_by_media(self, media_name: str) -> Optional[Dict[str, Any]]:
        for item in self._sink_inputs():
            properties = item.get("properties") or {}
            if properties.get("media.name") == media_name:
                return item
        return None

    def _capture_sink_has_streams(self) -> bool:
        try:
            index = self._sink_index(self.capture_sink)
        except AssertionError:
            return False
        return any(item.get("sink") == index for item in self._sink_inputs())

    def _stream_summary(self) -> str:
        try:
            rows = []
            for item in self._sink_inputs():
                properties = item.get("properties") or {}
                rows.append("%r on sink %s (pid %s)" % (
                    properties.get("media.name"), item.get("sink"),
                    properties.get("application.process.id")))
            return "; ".join(rows) or "<no playback streams>"
        except Exception:
            return "<pactl list sink-inputs failed>"

    def _sink_summary(self) -> str:
        try:
            return "; ".join("%s=%s" % (sink.get("name"), sink.get("index"))
                             for sink in self._sinks()) or "<no sinks>"
        except Exception:
            return "<pactl list sinks failed>"

    def _stream_sink_name(self, media_name: str) -> str:
        item = self._stream_by_media(media_name)
        if item is None:
            return "<missing>"
        try:
            names = {int(sink["index"]): sink["name"] for sink in self._sinks()}
        except Exception:
            return "<sink %s>" % (item.get("sink"),)
        return names.get(item.get("sink"), "<sink %s>" % (item.get("sink"),))

    @staticmethod
    def _read_log(path: Any) -> str:
        if path is None:
            return "<no log>"
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "<no log>"
        return text[-4000:]

    def _wait_for(self, description: str, probe: Any, timeout: float = 6.0) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            time.sleep(0.03)
        self.fail("timed out waiting for %s; streams: %s" % (description, self._stream_summary()))

    def _wait_stream_on(self, player: subprocess.Popen, sink_name: str) -> Dict[str, Any]:
        media = self._stream_names[player.pid]
        sink_index = self._sink_index(sink_name)

        def probe() -> Optional[Dict[str, Any]]:
            item = self._stream_by_media(media)
            if item is not None and item.get("sink") == sink_index:
                return item
            return None

        try:
            return self._wait_for("stream %r to play on %s" % (media, sink_name), probe)
        except AssertionError:
            self.fail("stream %r never reached %s; sinks: %s; streams: %s; "
                      "afd modules: %s\nplayer log:\n%s" % (
                          media, sink_name, self._sink_summary(), self._stream_summary(),
                          [module_id for module_id, _, arguments in self._modules()
                           if self.capture_sink in arguments],
                          self._read_log(self._player_logs.get(player.pid))))

    # --------------------------------------------------------------- players

    def _start_player(self, suffix: str, tones: Sequence[int],
                      layout: Optional[str] = None, device: Optional[str] = None,
                      rate: int = RATE,
                      env: Optional[Dict[str, str]] = None) -> subprocess.Popen:
        """Play one tone per channel into a null sink of this test (default: its speakers)."""
        media = self.media_prefix + suffix
        layout = layout or self._layout
        self.assertEqual(len(tones), len(formats.layout_channels(layout)))
        expression = "|".join("%.4f*sin(2*PI*%d*t)" % (AMPLITUDE, frequency)
                              for frequency in tones)
        source = "aevalsrc=%s:s=%d:c=%s:d=%.1f" % (
            expression, rate, layout, PLAYER_SECONDS)
        command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-re",
                   "-f", "lavfi", "-i", source,
                   "-channel_layout", layout, "-ar", str(rate),
                   "-c:a", "pcm_s16le",
                   "-f", "pulse", "-device", device or self.speakers,
                   "-stream_name", media, "-y", "-"]
        environment = dict(os.environ)
        environment.update(env or {})
        log_path = self.scratch / ("player_%s.log" % suffix)
        log = open(str(log_path), "wb")
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=log,
                                       env=environment)
        except Exception:
            log.close()
            raise
        self._stream_names[process.pid] = media
        self._player_logs[process.pid] = log_path
        self.addCleanup(self._stop_process, process, log)
        return process

    @staticmethod
    def _stop_process(process: subprocess.Popen, log: Any) -> None:
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3.0)
        except Exception:
            pass
        finally:
            try:
                log.close()
            except Exception:
                pass

    @staticmethod
    def _stop_owner(process: subprocess.Popen, log: Any) -> None:
        """Kill the owner's whole session: it may have a `pactl subscribe` child."""
        try:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=3.0)
        except Exception:
            pass
        finally:
            try:
                log.close()
            except Exception:
                pass

    # ----------------------------------------------------------------- taps

    def _open_tap(self, selectors: Sequence[str], listen: bool = True,
                  wait_s: float = 3.0, follow: bool = True) -> Any:
        request = contracts.TapRequest(mode="isolate", sink=self.speakers,
                                       selectors=tuple(selectors), listen=listen,
                                       follow=follow, wait_s=wait_s)
        tap = self.server.open_tap(request)
        self.addCleanup(self._safe_close_tap, tap)
        return tap

    def _safe_close_tap(self, tap: Any) -> None:
        try:
            tap.close()
        except Exception:
            pass

    def _close_tap(self, tap: Any) -> Any:
        return tap.close()

    def _assert_tap_shape(self, tap: Any) -> None:
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.sink_name, self.capture_sink)
        self.assertEqual(contracts.capture_sink_name(), self.capture_sink)
        self.assertEqual(tap.spec.rate, RATE)
        self.assertEqual(tap.spec.channels, len(self._channels))
        self.assertEqual(tuple(tap.channels), self._channels)
        sinks = {sink.name: sink for sink in self.server.list_sinks()}
        self.assertIn(self.capture_sink, sinks)
        capture = sinks[self.capture_sink]
        self.assertEqual(capture.spec.rate, RATE)
        self.assertEqual(capture.spec.channels, len(self._channels))
        self.assertEqual(tuple(capture.channels), self._channels)
        self.assertEqual(tuple(capture.channel_map), self._pulse_map)
        self.assertFalse(capture.is_default)
        self.assertEqual(tap.source, capture.monitor_source)
        self.assertIn(self.speakers, sinks)
        self.assertFalse(sinks[self.speakers].is_default)

    def _assert_tap_streams(self, tap: Any, names: Sequence[str]) -> None:
        streams = tuple(tap.streams())
        self.assertEqual([stream.media_name for stream in streams], list(names))
        for stream in streams:
            self.assertEqual(tuple(stream.channels), self._channels)
            self.assertEqual(stream.spec.rate, RATE)
            self.assertEqual(stream.spec.channels, len(self._channels))

    # ------------------------------------------------------------- recording

    def _frames(self, seconds: float) -> int:
        return int(round(RATE * seconds))

    def _capture_monitor(self, tap: Any, seconds: float, tag: str) -> array.array:
        channels = len(tap.channels)
        pulse_map = formats.ff_to_pulse_map(tuple(tap.channels))
        return self._capture(tap.source, channels, pulse_map,
                             self._frames(seconds), tag)

    def _capture(self, source: str, channels: int, pulse_map: Sequence[str],
                 frames: int, tag: str) -> array.array:
        raw_path = self.scratch / (tag + ".raw")
        log_path = self.scratch / (tag + ".parec.log")
        command = [self.parec, "--raw", "--format=float32le", "--rate=%d" % RATE,
                   "--channels=%d" % channels,
                   "--channel-map=" + ",".join(pulse_map),
                   "--device=" + source, "--latency-msec=50"]
        log = open(str(log_path), "wb")
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=log)
        expected = frames * channels * SAMPLE_BYTES
        try:
            data = _read_exact(process.stdout, expected, time.monotonic() + 10.0)
        except Exception as exc:
            self.fail("parec from %s failed: %s\n%s"
                      % (source, exc, self._read_log(log_path)))
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3.0)
            finally:
                process.stdout.close()
                log.close()
        self.assertEqual(len(data), expected)
        raw_path.write_bytes(data)
        samples = array.array("f")
        samples.frombytes(data)
        if sys.byteorder != "little":
            samples.byteswap()
        return samples

    def _assert_channel_tones(self, samples: Sequence[float],
                              expected: Sequence[Sequence[int]]) -> None:
        channels = len(self._channels)
        self.assertEqual(len(expected), channels)
        frames = self._frames(WINDOW_SECONDS)
        self.assertGreaterEqual(len(samples) // channels, frames)
        start = _best_window(samples, channels, frames)
        frequencies = sorted({frequency for group in expected for frequency in group})
        for channel in range(channels):
            amplitudes = {frequency: _tone_amplitude(samples, channels, channel,
                                                    start, frames, frequency)
                          for frequency in frequencies}
            own = [amplitudes[frequency] for frequency in expected[channel]]
            reference = max(own)
            self.assertGreater(reference, AMPLITUDE / 2.0,
                               "channel %s lost its tone: %r"
                               % (self._channels[channel], amplitudes))
            self.assertLess(reference, AMPLITUDE * 2.0,
                            "channel %s is too loud: %r"
                            % (self._channels[channel], amplitudes))
            for frequency in expected[channel]:
                self.assertGreater(amplitudes[frequency], AMPLITUDE / 2.0,
                                   "channel %s lacks %d Hz: %r"
                                   % (self._channels[channel], frequency, amplitudes))
            for frequency in frequencies:
                if frequency in expected[channel]:
                    continue
                ratio = amplitudes[frequency] / reference
                level = 20.0 * math.log10(max(ratio, 1e-12))
                self.assertLess(level, -60.0,
                                "crosstalk: channel %s carries %d Hz at %.1f dB"
                                % (self._channels[channel], frequency, level))

    def _assert_environment_restored(self, player: subprocess.Popen) -> None:
        self._wait_stream_on(player, self.speakers)
        self._wait_for("afd modules to unload",
                       lambda: not self._modules_mentioning(self.capture_sink))
        self.assertEqual(self._default_sink(), self.baseline_default)
        names = [sink.name for sink in self.server.list_sinks()]
        self.assertNotIn(self.capture_sink, names)
        self.assertIn(self.speakers, names)
        self.assertTrue(self._modules_mentioning("sink_name=" + self.speakers))
        self.assertEqual(self.server.state(), "inactive")

    # ---------------------------------------------------------------- repairs

    def _start_owner(self, selector: str) -> subprocess.Popen:
        marker = self.scratch / "owner.json"
        log_path = self.scratch / "owner.log"
        environment = dict(os.environ)
        root = str(Path(__file__).resolve().parents[2])
        previous = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = root if not previous else root + os.pathsep + previous
        log = open(str(log_path), "wb")
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", _OWNER_CODE, str(marker), selector, self.speakers],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                cwd=root, env=environment, start_new_session=True)
        except Exception:
            log.close()
            raise
        self._owner = process
        self._owner_marker = marker
        self._owner_log = log_path
        self.addCleanup(self._stop_owner, process, log)
        return process

    def _wait_owner_marker(self) -> Dict[str, Any]:
        marker = self._owner_marker
        error_path = Path(str(marker) + ".error")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if marker.exists():
                return json.loads(marker.read_text(encoding="utf-8"))
            if error_path.exists():
                self.fail("owner failed to open a tap:\n%s"
                          % error_path.read_text(encoding="utf-8", errors="replace"))
            if self._owner is not None and self._owner.poll() is not None:
                self.fail("owner exited with %r before opening a tap:\n%s"
                          % (self._owner.returncode, self._read_log(self._owner_log)))
            time.sleep(0.03)
        self.fail("timed out waiting for the owner tap; log:\n%s"
                  % self._read_log(self._owner_log))

    # ----------------------------------------------------------------- tests

    def _fidelity_case(self, layout: str) -> None:
        self._prepare(layout)
        player = self._start_player("main", self._tones)
        self._wait_stream_on(player, self.speakers)
        tap = self._open_tap((re.escape(self.media_prefix),))
        self._wait_stream_on(player, tap.sink_name)
        self._assert_tap_shape(tap)
        media = self._stream_names[player.pid]
        self._wait_for("tap to report its first stream",
                       lambda: media in [stream.media_name for stream in tap.streams()])
        self._assert_tap_streams(tap, [media])
        samples = self._capture_monitor(tap, CAPTURE_SECONDS, "capture")
        self._assert_channel_tones(samples, [(frequency,) for frequency in self._tones])

        heard = self._capture(self.speakers + ".monitor", len(self._channels),
                              self._pulse_map, self._frames(CAPTURE_SECONDS), "listen")
        frames = self._frames(WINDOW_SECONDS)
        start = _best_window(heard, len(self._channels), frames)
        levels = _channel_rms(heard, len(self._channels), start, frames)
        self.assertGreater(max(levels), 0.01,
                           "listen did not reach the speakers monitor: %r" % (levels,))
        self._wait_stream_on(player, tap.sink_name)

        report = self._close_tap(tap)
        self.assertGreaterEqual(
            report.streams_restored, 1,
            "close restored no stream: player is on %s; sinks: %s; streams: %s"
            % (self._stream_sink_name(self._stream_names[player.pid]),
               self._sink_summary(), self._stream_summary()))
        self.assertGreaterEqual(report.modules_unloaded, 1)
        self._assert_environment_restored(player)

    def test_stereo_isolate_keeps_exactly_two_channels(self) -> None:
        self._fidelity_case("stereo")

    def test_5_1_back_isolate_keeps_its_channel_map(self) -> None:
        self._fidelity_case("5.1")

    def test_7_1_isolate_keeps_its_channel_map(self) -> None:
        self._fidelity_case("7.1")

    def test_follow_takes_a_second_matching_stream(self) -> None:
        self._prepare("stereo")
        first = self._start_player("first", (300, 500))
        self._wait_stream_on(first, self.speakers)
        tap = self._open_tap((re.escape(self.media_prefix),))
        self._wait_stream_on(first, tap.sink_name)

        second = self._start_player("second", FOLLOW_TONES)
        self._wait_stream_on(second, tap.sink_name)
        names = [self._stream_names[first.pid], self._stream_names[second.pid]]
        self._wait_for("tap to follow the second stream",
                       lambda: [stream.media_name for stream in tap.streams()] == names)
        self._assert_tap_streams(tap, names)

        samples = self._capture_monitor(tap, CAPTURE_SECONDS, "follow")
        self._assert_channel_tones(samples, [(300, 400), (500, 600)])
        self._wait_stream_on(first, tap.sink_name)
        self._wait_stream_on(second, tap.sink_name)

        report = self._close_tap(tap)
        self.assertGreaterEqual(
            report.streams_restored, 2,
            "close restored %d of 2 streams: first on %s, second on %s; sinks: %s"
            % (report.streams_restored, self._stream_sink_name(names[0]),
               self._stream_sink_name(names[1]), self._sink_summary()))
        self._assert_environment_restored(first)
        self._wait_stream_on(second, self.speakers)

    def test_close_restores_placement_modules_and_default(self) -> None:
        self._prepare("5.1")
        player = self._start_player("close", self._tones)
        self._wait_stream_on(player, self.speakers)
        media = self._stream_names[player.pid]
        tap = self._open_tap((re.escape(self.media_prefix),))
        self._wait_stream_on(player, tap.sink_name)
        self._wait_for("tap to report its stream",
                       lambda: media in [stream.media_name for stream in tap.streams()])
        self.assertEqual(self._default_sink(), self.baseline_default)
        self.assertTrue(self._modules_mentioning(self.capture_sink))
        self.assertIsNone(player.poll(), "the player exited before the tap closed")
        self._wait_stream_on(player, tap.sink_name)

        report = self._close_tap(tap)
        self.assertGreaterEqual(
            report.streams_restored, 1,
            "close restored no stream: player is on %s; sinks: %s; streams: %s"
            % (self._stream_sink_name(media), self._sink_summary(), self._stream_summary()))
        self.assertGreaterEqual(report.modules_unloaded, 1)
        self._assert_environment_restored(player)

        second = tap.close()
        self.assertIsInstance(second, contracts.RestoreReport)
        self._wait_stream_on(player, self.speakers)
        self.assertEqual(self._default_sink(), self.baseline_default)

    def test_repair_after_owner_is_sigkilled(self) -> None:
        self._prepare("5.1")
        player = self._start_player("repair", self._tones)
        self._wait_stream_on(player, self.speakers)
        media = self._stream_names[player.pid]
        owner = self._start_owner(re.escape(self.media_prefix))
        payload = self._wait_owner_marker()
        self.assertEqual(payload.get("sink_name"), self.capture_sink)
        self.assertEqual(tuple(payload.get("channels") or ()), self._channels)
        self.assertEqual(payload.get("spec", {}).get("rate"), RATE)
        self.assertEqual(payload.get("spec", {}).get("channels"), len(self._channels))
        self._wait_stream_on(player, self.capture_sink)
        self.assertTrue(self._modules_mentioning(self.capture_sink))
        self.assertEqual(self._default_sink(), self.baseline_default)

        os.killpg(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5.0)
        self.assertEqual(owner.returncode, -signal.SIGKILL)
        self.assertEqual(self.server.state(), "stale")
        item = self._stream_by_media(media)
        self.assertIsNotNone(item)
        self.assertEqual(item.get("sink"), self._sink_index(self.capture_sink))

        report = self.server.repair()
        self.assertIsInstance(report, contracts.RestoreReport)
        self.assertGreaterEqual(
            report.streams_restored, 1,
            "repair restored no stream: player is on %s; sinks: %s; streams: %s"
            % (self._stream_sink_name(media), self._sink_summary(), self._stream_summary()))
        self.assertGreaterEqual(report.modules_unloaded, 1)
        self._assert_environment_restored(player)

    # ------------------------------------------- programs of unknown shape

    def _open_exec_tap(self, layout: Optional[str] = None) -> Any:
        """A capture sink for programs that start later. Only this test plays into it."""
        tap = self.server.open_tap(contracts.TapRequest(
            mode="exec", sink=self.speakers, layout=layout, listen=True))
        self.addCleanup(self._safe_close_tap, tap)
        self.assertEqual(tap.sink_name, self.capture_sink)
        self.assertEqual(self._default_sink(), self.baseline_default)
        return tap

    def _end_player(self, player: subprocess.Popen) -> None:
        """Stop a player while the tap is open: close() must find no stream to re-home."""
        media = self._stream_names[player.pid]
        player.terminate()
        player.wait(timeout=5.0)
        self._wait_for("stream %r to end" % media,
                       lambda: self._stream_by_media(media) is None)

    def _wait_reported(self, tap: Any, player: subprocess.Popen) -> None:
        media = self._stream_names[player.pid]
        self._wait_for("tap to report %r" % media,
                       lambda: media in [stream.media_name for stream in tap.streams()])

    def _assert_program_alone(self, samples: Sequence[float], sink: Sequence[str],
                              program: Sequence[str]) -> None:
        """Each program channel on its own position; every other sink channel all zeros."""
        count = len(sink)
        frames = self._frames(WINDOW_SECONDS)
        start = _best_window(samples, count, frames)
        for index, name in enumerate(sink):
            if name not in program:
                self.assertFalse(
                    any(samples[index::count]),
                    "channel %s must be digital silence for a %s program"
                    % (name, formats.layout_name(program)))
                continue
            amplitudes = {frequency: _tone_amplitude(samples, count, index, start,
                                                    frames, frequency)
                          for frequency in CHANNEL_TONES.values()}
            own = amplitudes[CHANNEL_TONES[name]]
            self.assertGreater(own, AMPLITUDE * 0.9,
                               "channel %s lost its tone: %r" % (name, amplitudes))
            self.assertLess(own, AMPLITUDE * 1.1,
                            "channel %s is not at unity gain: %r" % (name, amplitudes))
            for frequency, amplitude in amplitudes.items():
                if frequency == CHANNEL_TONES[name]:
                    continue
                level = 20.0 * math.log10(max(amplitude / own, 1e-12))
                self.assertLess(level, -60.0, "crosstalk: channel %s carries %d Hz at %.1f dB"
                                % (name, frequency, level))

    def _assert_exec_tap_gone(self) -> None:
        self._wait_for("afd modules to unload",
                       lambda: not self._modules_mentioning(self.capture_sink))
        self.assertEqual(self._default_sink(), self.baseline_default)
        self.assertEqual(self.server.state(), "inactive")

    def _node_upmix(self, media: str) -> Optional[bool]:
        item = self._stream_by_media(media)
        self.assertIsNotNone(item, "stream %r is gone" % media)
        node = str(item["properties"]["object.id"])
        dumped = json.loads(_text(_run([contracts.tool("pw-dump"), node]).stdout))
        for entry in dumped[0]["info"]["params"]["Props"]:
            flat = entry.get("params") or []
            values = dict(zip(flat[0::2], flat[1::2]))
            if "channelmix.upmix" in values:
                return bool(values["channelmix.upmix"])
        return None

    def _require_pipewire_tools(self) -> None:
        info = _text(_run([self.pactl, "info"]).stdout)
        if "PipeWire" not in info:
            self.skipTest("stream upmixing is a PipeWire feature")
        for name in ("pw-dump", "pw-cli"):
            if shutil.which(contracts.tool(name)) is None:
                self.skipTest("%s is not installed" % name)

    def _rear_level(self, source: str) -> float:
        """Loudest sample on the rear and side channels of a 7.1 source."""
        channels = formats.layout_channels("7.1")
        heard = self._capture(source, len(channels), formats.ff_to_pulse_map(channels),
                              self._frames(CAPTURE_SECONDS), "rear_%d" % time.monotonic_ns())
        return max(abs(value) for index in (4, 5, 6, 7)
                   for value in heard[index::len(channels)])

    def test_five_programs_into_one_7_1_sink_stay_on_their_own_channels(self) -> None:
        self._prepare("7.1")
        tap = self._open_exec_tap()
        self.assertEqual(tuple(tap.channels), formats.layout_channels("7.1"))
        self.assertEqual((tap.spec.rate, tap.spec.channels), (RATE, 8))
        expected = []
        for number, layout in enumerate(PROGRAMS):
            program = formats.layout_channels(layout)
            player = self._start_player("program%d" % number, _program_tones(layout),
                                        layout=layout, device=tap.sink_name)
            self._wait_stream_on(player, tap.sink_name)
            samples = self._capture_monitor(tap, CAPTURE_SECONDS, "program%d" % number)
            with self.subTest(program=layout):
                self._assert_program_alone(samples, tap.channels, program)
            self._wait_reported(tap, player)
            self._end_player(player)
            expected.append((self._stream_names[player.pid], program))

        # Every program has ended; the caller still learns what each one really had.
        reported = [(stream.media_name, tuple(stream.channels)) for stream in tap.streams()]
        self.assertEqual(reported, expected)
        self.assertEqual(tap.warnings, ())
        tap.close()
        self.assertEqual(
            [(stream.media_name, tuple(stream.channels)) for stream in tap.streams()],
            expected)
        self._assert_exec_tap_gone()

    def test_program_wider_than_the_sink_is_mixed_by_the_server_and_reported(self) -> None:
        self._prepare("7.1")
        tap = self._open_exec_tap()
        player = self._start_player("wide", _program_tones("7.1(wide)"),
                                    layout="7.1(wide)", device=tap.sink_name)
        self._wait_stream_on(player, tap.sink_name)
        self._wait_reported(tap, player)
        samples = self._capture_monitor(tap, CAPTURE_SECONDS, "wide")
        frames = self._frames(WINDOW_SECONDS)
        start = _best_window(samples, 8, frames)
        # FLC has no position on a 7.1 sink: PipeWire folds it into FL instead of dropping it.
        folded = _tone_amplitude(samples, 8, 0, start, frames, CHANNEL_TONES["FLC"])
        self.assertGreater(folded, AMPLITUDE / 2.0)
        named = [message for message in tap.warnings
                 if self._stream_names[player.pid] in message or "FLC, FRC" in message]
        self.assertEqual(len(named), 1, tap.warnings)
        self.assertIn("FLC, FRC", named[0])
        self.assertIn("--layout '7.1(wide)'", named[0])
        self._end_player(player)
        tap.close()
        self._assert_exec_tap_gone()

    def test_stream_born_upmixing_on_the_wide_sink_is_switched_off(self) -> None:
        self._require_pipewire_tools()
        self._prepare("7.1")
        tap = self._open_exec_tap()
        player = self._start_player("upmix", _program_tones("stereo"), layout="stereo",
                                    device=tap.sink_name, env=UPMIX_ENV)
        media = self._stream_names[player.pid]
        self._wait_stream_on(player, tap.sink_name)
        self._wait_reported(tap, player)
        self._wait_for("the upmix warning",
                       lambda: [m for m in tap.warnings if "first moments" in m])
        self.assertIs(self._node_upmix(media), False)
        samples = self._capture_monitor(tap, CAPTURE_SECONDS, "upmix")
        self._assert_program_alone(samples, tap.channels, formats.layout_channels("stereo"))

        # Keep the stream across close() on this test's own sink: its setting must return.
        item = self._stream_by_media(media)
        moved = _run([self.pactl, "move-sink-input", str(item["index"]), self.speakers])
        self.assertEqual(moved.returncode, 0, _text(moved.stderr))
        self._wait_stream_on(player, self.speakers)
        tap.close()
        self._assert_exec_tap_gone()
        self.assertIs(self._node_upmix(media), True)
        self.assertGreater(self._rear_level(self.speakers + ".monitor"), 0.01)

    def test_upmixing_stream_is_isolated_unmixed_into_a_wider_layout(self) -> None:
        self._require_pipewire_tools()
        self._prepare("7.1")
        player = self._start_player("widen", _program_tones("stereo"), layout="stereo",
                                    env=UPMIX_ENV)
        media = self._stream_names[player.pid]
        self._wait_stream_on(player, self.speakers)
        # The premise: on a 7.1 sink this stream really is widened by PipeWire.
        self.assertGreater(self._rear_level(self.speakers + ".monitor"), 0.01)

        tap = self.server.open_tap(contracts.TapRequest(
            mode="isolate", sink=self.speakers, selectors=(re.escape(self.media_prefix),),
            layout="7.1", listen=False, follow=False))
        self.addCleanup(self._safe_close_tap, tap)
        self._wait_stream_on(player, tap.sink_name)
        samples = self._capture_monitor(tap, CAPTURE_SECONDS, "widen")
        self._assert_program_alone(samples, tap.channels, formats.layout_channels("stereo"))
        self.assertEqual(tap.warnings, ())

        tap.close()
        self._assert_environment_restored(player)
        self.assertIs(self._node_upmix(media), True)
        self.assertGreater(self._rear_level(self.speakers + ".monitor"), 0.01)

    def test_off_rate_program_is_captured_at_the_rate_the_graph_carries(self) -> None:
        settings = _run([contracts.tool("pw-metadata"), "-n", "settings", "0"]) \
            if shutil.which(contracts.tool("pw-metadata")) else None
        if settings is None or settings.returncode != 0:
            self.skipTest("the graph rates are only readable through pw-metadata")
        text = _text(settings.stdout)
        allowed = re.search(r"key:'clock.allowed-rates' value:'([^']*)'", text)
        default = re.search(r"key:'clock.rate' value:'(\d+)'", text)
        self.assertIsNotNone(allowed)
        self.assertIsNotNone(default)
        self._prepare("stereo")
        player = self._start_player("offrate", self._tones, rate=44100)
        self._wait_stream_on(player, self.speakers)
        tap = self._open_tap((re.escape(self.media_prefix),), follow=False)
        self._wait_stream_on(player, tap.sink_name)
        resampled = [message for message in tap.warnings if "44100 Hz" in message]
        if "44100" in re.findall(r"\d+", allowed.group(1)):
            self.assertEqual(tap.spec.rate, 44100)
            self.assertEqual(resampled, [])
        else:
            # The graph cannot run at 44.1 kHz: asking the monitor for 44.1 kHz would
            # resample the already resampled program a second time.
            self.assertEqual(tap.spec.rate, int(default.group(1)))
            self.assertEqual(len(resampled), 1, tap.warnings)
        tap.close()
        self._assert_environment_restored(player)

    def test_listing_matching_and_missing_sink(self) -> None:
        self._prepare("stereo")
        player = self._start_player("listing", self._tones)
        self._wait_stream_on(player, self.speakers)
        media = self._stream_names[player.pid]

        sinks = {sink.name: sink for sink in self.server.list_sinks()}
        self.assertIn(self.speakers, sinks)
        sink = sinks[self.speakers]
        self.assertEqual(tuple(sink.channels), self._channels)
        self.assertEqual(tuple(sink.channel_map), self._pulse_map)
        self.assertEqual(sink.spec.rate, RATE)
        self.assertEqual(sink.spec.channels, len(self._channels))
        self.assertEqual(sink.monitor_source, self.speakers + ".monitor")
        self.assertFalse(sink.is_default)

        streams = self.server.list_streams()
        ours = [stream for stream in streams if stream.media_name == media]
        self.assertEqual(len(ours), 1)
        stream = ours[0]
        self.assertEqual(stream.sink_name, self.speakers)
        self.assertEqual(tuple(stream.channels), self._channels)
        self.assertEqual(stream.spec.rate, RATE)
        self.assertEqual(stream.spec.channels, len(self._channels))
        self.assertEqual(stream.pid, player.pid)

        self.assertEqual([item.index for item in
                          self.server.match_streams(streams, str(stream.index))],
                         [stream.index])
        self.assertIn(stream, self.server.match_streams(streams, re.escape(media)))
        self.assertIn(stream, self.server.match_streams(streams, re.escape(media.upper())))
        self.assertEqual(self.server.match_streams(streams, "afd-live-no-such-" + self.uid), [])
        with self.assertRaises(contracts.TargetNotFound):
            self.server.open_tap(contracts.TapRequest(mode="monitor",
                                                      sink=self.speakers + "_missing"))


if __name__ == "__main__":
    unittest.main()
