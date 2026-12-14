"""Live end-to-end helpers for the afd command line.

The tests in this package drive the real ``afd`` command against a real audio server. They
run only with ``AFD_LIVE=1``.

By default they start a PipeWire graph of their own (``pipewire``, ``wireplumber`` and
``pipewire-pulse`` in a private runtime directory, with every hardware monitor switched off
and no session bus). Nothing they do can reach the audio of the desktop they run on, so they
are free to take over that graph's default sink and to compare its complete state before and
after a capture.

``AFD_LIVE_SERVER=session`` runs them on the caller's own server instead, under the rules of
docs/CONTRACT.md: null sinks only, a capture sink and a runtime directory of their own, the
default sink never changed, no foreign stream moved, every module unloaded. Tests that would
take over the default sink are skipped there.

Temporary files go to ``AFD_TEST_SCRATCH`` (see tests/scratch.py); set
``AFD_KEEP_TEST_ARTIFACTS=1`` to keep the logs and recordings of a run.

Signals are synthesized with ffmpeg ``lavfi``. Tones sit on exact DFT bins of the analysis
window, so a crosstalk measurement is not blurred by spectral leakage.
"""
from __future__ import annotations

import array
import atexit
import ctypes
import fcntl
import importlib.util
import json
import math
import os
import pty
import shlex
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from afd import contracts, formats

from ..scratch import scratch_root

REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE = os.environ.get("AFD_LIVE") == "1"
SERVER_MODE = os.environ.get("AFD_LIVE_SERVER") or "private"
RATE = 48000

# -60 dBFS relative to the tone on its own channel.
CROSSTALK_RATIO = 10.0 ** (-60.0 / 20.0)

# One distinct tone per channel, in ffmpeg layout order. Every value is an even number of
# hertz, so a 0.5 s window at 48 kHz holds a whole number of cycles of each.
TONES: Dict[str, Tuple[int, ...]] = {
    "mono": (440,),
    "stereo": (440, 554),
    "5.1": (440, 554, 660, 110, 880, 990),
    "5.1(side)": (440, 554, 660, 110, 1100, 1210),
    "7.1": (440, 554, 660, 110, 880, 990, 1100, 1210),
}

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
PACTL = "pactl"
PACAT = "pacat"

# Other afd test runs on a shared session server name their objects like this.
_TEST_PREFIX = "afd_t_"


def live_only(obj: Any) -> Any:
    """Mark a test class or function as needing AFD_LIVE=1."""
    return unittest.skipUnless(LIVE, "live audio test: set AFD_LIVE=1")(obj)


def private_server_only(obj: Any) -> Any:
    """Mark a test that takes over the default sink: never on somebody's own server."""
    return unittest.skipUnless(
        SERVER_MODE == "private",
        "takes over the default sink; runs on the private test server only",
    )(obj)


# --- the private audio server ---------------------------------------------------------------

# WirePlumber 0.5 reads the profile, 0.4 the Lua settings; each ignores the other's file.
_NO_HARDWARE = {
    "wireplumber.conf.d/90-no-hardware.conf": """\
wireplumber.profiles = {
  main = {
    hardware.audio = disabled
    hardware.bluetooth = disabled
    hardware.video-capture = disabled
  }
}
""",
    "main.lua.d/90-no-hardware.lua": """\
alsa_monitor.enabled = false
v4l2_monitor.enabled = false
libcamera_monitor.enabled = false
""",
    "bluetooth.lua.d/90-no-hardware.lua": "bluez_monitor.enabled = false\n",
}


def _stop_with_parent() -> None:
    # PR_SET_PDEATHSIG: a test run killed outright must not leave its daemons behind.
    ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)


class PrivateServer:
    """A PipeWire graph that exists only for this test run."""

    DAEMONS = ("pipewire", "wireplumber", "pipewire-pulse")

    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / "rt"
        self.home = root / "home"
        self.config = root / "config"
        self._processes: List[subprocess.Popen] = []
        self._logs: List[Any] = []

    def environment(self) -> Dict[str, str]:
        """What points pactl, ffmpeg, the PipeWire tools and afd at this server, and only it."""
        return {
            "XDG_RUNTIME_DIR": str(self.runtime),
            "PIPEWIRE_RUNTIME_DIR": str(self.runtime),
            "PULSE_SERVER": "unix:%s" % (self.runtime / "pulse" / "native"),
            "PULSE_RUNTIME_PATH": str(self.runtime / "pulse"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            # No session bus: no device reservation, no portal, no desktop notification.
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=%s" % (self.root / "no-session-bus"),
        }

    def _daemon_environment(self) -> Dict[str, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
        env.update(self.environment())
        del env["PULSE_SERVER"]
        return env

    def start(self) -> None:
        missing = [name for name in self.DAEMONS if shutil.which(name) is None]
        if missing:
            raise unittest.SkipTest(
                "the private test server needs %s; AFD_LIVE_SERVER=session uses your own "
                "server instead" % ", ".join(missing)
            )
        socket_path = self.runtime / "pulse" / "native"
        if len(str(socket_path)) > 100:
            raise unittest.SkipTest("scratch path too long for a unix socket: %s" % socket_path)
        for path in (self.runtime, self.home, self.root / "state", self.root / "cache"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, text in _NO_HARDWARE.items():
            path = self.config / "wireplumber" / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(text, encoding="ascii")
        try:
            self._spawn("pipewire")
            self._wait(lambda: (self.runtime / "pipewire-0").exists(), "the pipewire socket")
            self._spawn("wireplumber")
            self._spawn("pipewire-pulse")
            self._wait(socket_path.exists, "the pulse socket")
            self._wait(self._has_default_sink, "a default sink")
            cards = self._pactl("list", "short", "cards")
            if cards is None or cards.strip():
                raise unittest.SkipTest(
                    "the private test server sees hardware devices; refusing to run on it: %r" % cards)
        except unittest.SkipTest:
            self.stop()
            raise

    def _spawn(self, name: str) -> None:
        log = open(str(self.root / (name + ".txt")), "w", encoding="utf-8", errors="replace")
        self._logs.append(log)
        self._processes.append(subprocess.Popen(
            [name], env=self._daemon_environment(), cwd=str(self.root),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, preexec_fn=_stop_with_parent,
        ))

    def _pactl(self, *args: str) -> Optional[str]:
        env = dict(self._daemon_environment(), PULSE_SERVER=self.environment()["PULSE_SERVER"])
        try:
            proc = subprocess.run(
                [PACTL] + list(args), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    def _has_default_sink(self) -> bool:
        name = (self._pactl("get-default-sink") or "").strip()
        return bool(name) and not name.startswith("@")

    def _wait(self, ready: Callable[[], bool], what: str, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready():
                return
            dead = [proc.args[0] for proc in self._processes if proc.poll() is not None]
            if dead:
                raise unittest.SkipTest("private test server: %s exited (logs in %s)" % (dead[0], self.root))
            time.sleep(0.05)
        raise unittest.SkipTest("private test server: no %s after %gs (logs in %s)" % (what, timeout, self.root))

    def stop(self) -> None:
        for proc in reversed(self._processes):
            if proc.poll() is None:
                proc.terminate()
        for proc in self._processes:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self._processes = []
        for log in self._logs:
            log.close()
        self._logs = []
        if os.environ.get("AFD_KEEP_TEST_ARTIFACTS") != "1":
            shutil.rmtree(str(self.root), ignore_errors=True)


_private_server: Optional[PrivateServer] = None


def private_server() -> PrivateServer:
    """The run's private server, started on first use and stopped when the run ends."""
    global _private_server
    if _private_server is None:
        server = PrivateServer(scratch_root("live") / ("server-%d" % os.getpid()))
        server.start()
        atexit.register(server.stop)
        _private_server = server
    return _private_server


# --- signals --------------------------------------------------------------------------------

def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def tail_text(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "<cannot read %s: %s>" % (path, exc)
    return text[-limit:]


def _pid_alive(pid: int) -> bool:
    """True while the process exists and is not a zombie."""
    try:
        text = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    try:
        return text.rsplit(")", 1)[1].split()[0] != "Z"
    except IndexError:
        return True


def _goertzel(samples: array.array, channels: int, channel: int, rate: int,
              frequency: float, start: int, count: int) -> float:
    """Amplitude of ``frequency`` in one channel of interleaved samples."""
    coefficient = 2.0 * math.cos(2.0 * math.pi * frequency / rate)
    s1 = 0.0
    s2 = 0.0
    for position in range(start * channels + channel, (start + count) * channels, channels):
        s0 = samples[position] + coefficient * s1 - s2
        s2 = s1
        s1 = s0
    power = s1 * s1 + s2 * s2 - coefficient * s1 * s2
    return 2.0 * math.sqrt(max(power, 0.0)) / count


def program_source(layout: str, lead: float, program: float, tail: float,
                   tones: Optional[Sequence[int]] = None,
                   amplitude: float = 0.1) -> str:
    """ffmpeg lavfi source: one cosine per channel, gated to known silence.

    The cosine starts at full amplitude, so the first program sample is far above any silence
    threshold, and everything outside ``[lead, lead+program)`` is exactly zero: the program
    has an exact first and last sample.
    """
    channels = formats.layout_channels(layout)
    frequencies = tuple(tones if tones is not None else TONES[layout])
    if len(frequencies) != len(channels):
        raise ValueError("need one tone per channel for %s" % layout)
    gate = "gte(t,%g)*lt(t,%g)" % (lead, lead + program)
    expressions = [
        "%g*cos(2*PI*%g*(t-%g))*%s" % (amplitude, frequency, lead, gate)
        for frequency in frequencies
    ]
    # The filter-graph parser takes the commas inside gte()/lt() for option separators
    # unless the whole expression list is quoted.
    return "aevalsrc='%s':sample_rate=%d:channel_layout=%s:duration=%g" % (
        "|".join(expressions), RATE, layout, lead + program + tail,
    )


def player_command(source: str, layout: str, name: str, device: Optional[str],
                   to_the_last_sample: bool = False) -> List[str]:
    """A command that plays a lavfi source as 16-bit PCM with `layout` as its channel map.

    `name` becomes the stream's application and media name. Without `device` the stream goes
    where the server (or ``PULSE_SINK``) puts it. ffmpeg's own pulse output exits without
    waiting for what it queued, which loses the end of a program that does not end in
    silence; `to_the_last_sample` plays through pacat, which drains first.
    """
    channels = formats.layout_channels(layout)
    render = [FFMPEG, "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", source,
              "-ar", str(RATE), "-ac", str(len(channels)), "-c:a", "pcm_s16le"]
    default_map = formats.LAYOUTS.get(formats.FFMPEG_DEFAULT_LAYOUT.get(len(channels), "")) == channels
    if default_map and not to_the_last_sample:
        play = ["-f", "pulse", "-name", name, "-stream_name", name]
        if device:
            play.extend(["-device", device])
        return render + play + [name]
    # ffmpeg's pulse output announces its default map for the channel count, so 5.1(side)
    # would reach the server labelled as 5.1 with rear channels. pacat states the map.
    if shutil.which(PACAT) is None:
        raise unittest.SkipTest("playing %s with its own channel map needs pacat" % layout)
    play = [PACAT, "--playback", "--raw", "--format=s16le", "--rate=%d" % RATE,
            "--channels=%d" % len(channels),
            "--channel-map=" + ",".join(formats.ff_to_pulse_map(channels)),
            "--client-name=" + name, "--stream-name=" + name]
    if device:
        play.append("--device=" + device)
    return ["sh", "-c", "%s | %s" % (shlex.join(render + ["-f", "s16le", "-"]), shlex.join(play))]


@dataclass(frozen=True)
class ServerState:
    default_sink: str
    modules: Tuple[Tuple[str, str], ...]
    sinks: Tuple[str, ...]
    streams: Tuple[Tuple[int, str, str], ...]      # (index, application.name, sink)


@dataclass
class Audio:
    rate: int
    channels: int
    samples: array.array

    @property
    def frames(self) -> int:
        return len(self.samples) // self.channels


@dataclass
class Player:
    name: str
    sink: str
    layout: str
    lead: float
    started: float          # time.monotonic() just before the process was created
    process: subprocess.Popen
    log_path: Path


@dataclass
class Running:
    """An afd command started in the background."""
    what: str
    process: subprocess.Popen
    stdout_path: Path
    stderr_path: Path


@dataclass
class Finished:
    returncode: int
    stdout: str
    stderr: str


class Terminal:
    """An afd command running in a terminal of its own, as a user would start it."""

    def __init__(self, command: Sequence[str], env: Dict[str, str], cwd: str) -> None:
        self.what = "afd in a terminal"
        self._master, slave = pty.openpty()

        def take_terminal() -> None:
            # The child is a session leader by now; this makes the pty its controlling
            # terminal, so keys typed into it signal the child's foreground process group.
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self.process = subprocess.Popen(
                list(command), env=env, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True, preexec_fn=take_terminal,
            )
        finally:
            os.close(slave)
        self._chunks: List[bytes] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while True:
            try:
                chunk = os.read(self._master, 65536)
            except OSError:      # EIO: every process of the terminal is gone
                return
            if not chunk:
                return
            self._chunks.append(chunk)

    def press_interrupt(self) -> None:
        """Ctrl-C, typed into the terminal."""
        os.write(self._master, b"\x03")

    def text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", "replace")

    def wait(self, timeout: float) -> int:
        returncode = self.process.wait(timeout=timeout)
        self._reader.join(timeout=5)
        return returncode

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        try:
            os.close(self._master)
        except OSError:
            pass
        self._reader.join(timeout=5)


class LiveCase(unittest.TestCase):
    """Base class: prerequisites, a server environment of the test's own, hard cleanup."""

    maxDiff = 8000

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        missing = [name for name in (FFMPEG, FFPROBE, PACTL) if shutil.which(name) is None]
        if missing:
            raise unittest.SkipTest("missing live-test tools: %s" % ", ".join(missing))
        absent = [name for name in ("afd.server", "afd.capture", "afd.post")
                  if importlib.util.find_spec(name) is None]
        if absent:
            raise unittest.SkipTest("not importable: %s" % ", ".join(absent))
        if SERVER_MODE == "private":
            cls.server_env = private_server().environment()
        elif SERVER_MODE == "session":
            cls.server_env = {}
            info = subprocess.run(
                [PACTL, "info"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True, timeout=20,
            )
            if info.returncode != 0:
                raise unittest.SkipTest("no reachable audio server: %s" % info.stderr.strip())
        else:
            raise unittest.SkipTest("AFD_LIVE_SERVER must be private or session, not %r" % SERVER_MODE)

    def setUp(self) -> None:
        super().setUp()
        self.private = SERVER_MODE == "private"
        self.base = _TEST_PREFIX + "cli_" + uuid.uuid4().hex[:10]
        self.capture_sink = self.base + "_sink"
        self.speakers = self.base + "_speakers"
        self.run_dir = scratch_root("live") / self.base
        self.artifacts = self.run_dir / "artifacts"
        self.log_dir = self.run_dir / "logs"
        self.runtime_dir = self.run_dir / "runtime"
        for path in (self.artifacts, self.log_dir, self.runtime_dir,
                     self.run_dir / "config", self.run_dir / "tmp"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)

        self.tool_env = {key: value for key, value in os.environ.items()
                         if not key.startswith(("AFD_", "PULSE_", "PIPEWIRE_"))}
        self.tool_env.update(self.server_env)
        self.tool_env.update({"TMPDIR": str(self.run_dir / "tmp"), "LC_ALL": "C", "LANG": "C"})
        self.env = dict(self.tool_env)
        self.env.update({
            "AFD_SINK_NAME": self.capture_sink,
            "AFD_RUNTIME_DIR": str(self.runtime_dir),
            "AFD_NOTIFY": "0",
            "XDG_CONFIG_HOME": str(self.run_dir / "config"),
            "PYTHONPATH": str(REPO_ROOT),
        })

        self._procs: List[subprocess.Popen] = []
        self._groups: List[int] = []            # players: a shell pipeline dies as a group
        self._modules: List[int] = []
        self._handles: List[Any] = []
        self._logs = 0
        self._afd_used = False
        self._previous_default: Optional[str] = None
        self.addCleanup(self._cleanup)

    # -- processes ----------------------------------------------------------------------

    def _log(self, name: str) -> Path:
        self._logs += 1
        return self.log_dir / ("%02d-%s.txt" % (self._logs, name))

    def _open(self, path: Path) -> Any:
        handle = open(str(path), "w", encoding="utf-8", errors="replace")
        self._handles.append(handle)
        return handle

    def _afd(self, args: Sequence[Any]) -> List[str]:
        arguments = [str(arg) for arg in args]
        if arguments and arguments[0] in ("record", "run", "start", "toggle", "stop"):
            self._afd_used = True
        return [sys.executable, "-m", "afd"] + arguments

    def cli(self, args: Sequence[Any], timeout: float = 120) -> Finished:
        """Run the real command line to completion in this test's environment."""
        command = self._afd(args)
        log = self._log("afd-" + str(args[0]))
        try:
            proc = subprocess.run(
                command, cwd=str(self.run_dir), env=self.env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            log.write_text("$ %s\ntimed out\n%s\n%s\n" % (
                shlex.join(command), _as_text(exc.stdout), _as_text(exc.stderr)), encoding="utf-8")
            self.fail("`%s` timed out after %gs" % (shlex.join(command), timeout))
        log.write_text("$ %s\nexit %s\n--- stdout ---\n%s\n--- stderr ---\n%s\n" % (
            shlex.join(command), proc.returncode, proc.stdout, proc.stderr), encoding="utf-8")
        return Finished(proc.returncode, proc.stdout, proc.stderr)

    def cli_ok(self, args: Sequence[Any], timeout: float = 120) -> Finished:
        finished = self.cli(args, timeout)
        self.assert_ok(finished, "afd " + " ".join(str(arg) for arg in args))
        return finished

    def cli_background(self, args: Sequence[Any]) -> Running:
        command = self._afd(args)
        name = "afd-%s-background" % args[0]
        stdout_path = self._log(name + "-stdout")
        stderr_path = self._log(name + "-stderr")
        try:
            proc = subprocess.Popen(
                command, cwd=str(self.run_dir), env=self.env, stdin=subprocess.DEVNULL,
                stdout=self._open(stdout_path), stderr=self._open(stderr_path),
            )
        except OSError as exc:
            self.fail("cannot start `%s`: %s" % (shlex.join(command), exc))
        self._procs.append(proc)
        return Running("afd " + " ".join(str(arg) for arg in args), proc, stdout_path, stderr_path)

    def cli_terminal(self, args: Sequence[Any]) -> Terminal:
        terminal = Terminal(self._afd(args), self.env, str(self.run_dir))
        self.addCleanup(terminal.close)
        return terminal

    def finish(self, running: Running, timeout: float = 120) -> Finished:
        """Wait for a background afd command and require success."""
        try:
            returncode = running.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._terminate(running.process)
            self.fail("%s did not exit within %gs\n%s" % (
                running.what, timeout, tail_text(running.stderr_path)))
        finished = Finished(
            returncode,
            running.stdout_path.read_text(encoding="utf-8", errors="replace"),
            running.stderr_path.read_text(encoding="utf-8", errors="replace"),
        )
        self.assert_ok(finished, running.what)
        return finished

    def assert_ok(self, finished: Finished, what: str) -> None:
        if finished.returncode != 0:
            self.fail("%s exited %s\n--- stdout ---\n%s\n--- stderr ---\n%s" % (
                what, finished.returncode, finished.stdout, finished.stderr))

    def summary(self, finished: Finished) -> Dict[str, Any]:
        """The one JSON document a `--json` command printed."""
        lines = finished.stdout.splitlines()
        self.assertEqual(len(lines), 1, "--json printed more than its document: %r" % finished.stdout)
        return json.loads(lines[0])

    def _terminate(self, proc: subprocess.Popen) -> None:
        if proc.pid in self._groups:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        elif proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def wait_for(self, predicate: Callable[[], Any], timeout: float, description: str,
                 running: Any = None) -> Any:
        """Poll until `predicate` holds; fail early when `running` has exited."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            if running is not None and running.process.poll() is not None:
                said = running.text() if isinstance(running, Terminal) else tail_text(running.stderr_path)
                self.fail("%s exited %s while waiting for %s\n%s" % (
                    running.what, running.process.returncode, description, said))
            time.sleep(0.05)
        self.fail("timed out after %gs waiting for %s" % (timeout, description))

    # -- pactl --------------------------------------------------------------------------

    def pactl(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [PACTL] + list(args), env=self.tool_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=20,
        )

    def pactl_json(self, *args: str) -> List[Dict[str, Any]]:
        proc = self.pactl("-f", "json", *args)
        if proc.returncode != 0:
            self.fail("pactl %s failed: %s" % (" ".join(args), proc.stderr.strip()))
        value = json.loads(proc.stdout) if proc.stdout.strip() else []
        return value if isinstance(value, list) else []

    def sink_names(self) -> List[str]:
        return [str(sink.get("name", "")) for sink in self.pactl_json("list", "sinks")]

    def default_sink(self) -> str:
        proc = self.pactl("get-default-sink")
        if proc.returncode != 0:
            self.fail("cannot read the default sink: %s" % proc.stderr.strip())
        return proc.stdout.strip()

    def module_entries(self) -> List[Tuple[int, str, str]]:
        """(index, name, arguments) of every loaded module.

        From the short listing: ``pactl -f json list modules`` carries no module index on
        PipeWire. An argument that spans several lines continues on lines without an index.
        """
        proc = self.pactl("list", "short", "modules")
        if proc.returncode != 0:
            self.fail("pactl list short modules failed: %s" % proc.stderr.strip())
        entries: List[List[Any]] = []
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip().isdigit():
                entries.append([int(parts[0]), parts[1], parts[2] if len(parts) > 2 else ""])
            elif entries:
                entries[-1][2] += "\n" + line
        return [(index, name, " ".join(argument.split())) for index, name, argument in entries]

    def _streams(self) -> List[Tuple[int, str, str]]:
        sinks = {int(sink.get("index", -1)): str(sink.get("name", ""))
                 for sink in self.pactl_json("list", "sinks")}
        streams = []
        for item in self.pactl_json("list", "sink-inputs"):
            properties = item.get("properties") or {}
            streams.append((
                int(item.get("index", -1)),
                str(properties.get("application.name", "")),
                sinks.get(int(item.get("sink", -1)), "#%s" % item.get("sink")),
            ))
        return streams

    def _foreign_test_object(self, text: str) -> bool:
        """On a shared server: something another afd test run created, not this test."""
        return not self.private and _TEST_PREFIX in text and self.base not in text

    def server_state(self) -> ServerState:
        return ServerState(
            default_sink=self.default_sink(),
            modules=tuple(sorted(
                (name, argument) for _index, name, argument in self.module_entries()
                if not self._foreign_test_object(argument)
            )),
            sinks=tuple(sorted(name for name in self.sink_names()
                               if not self._foreign_test_object(name))),
            streams=tuple(sorted(
                stream for stream in self._streams()
                if not self._foreign_test_object(stream[1] + " " + stream[2])
            )),
        )

    def _moved_streams(self, before: ServerState, after: ServerState) -> List[Tuple[Any, ...]]:
        """Streams that are not on the sink they were on.

        On the private server the stream lists must be equal. On somebody's own server other
        programs start and stop playing meanwhile, which afd neither causes nor prevents, so
        only streams that exist at both moments are compared.
        """
        if self.private:
            return sorted(set(before.streams) ^ set(after.streams))
        placed = {index: sink for index, _name, sink in after.streams}
        return [stream for stream in before.streams
                if stream[0] in placed and placed[stream[0]] != stream[2]]

    def assert_state_restored(self, before: ServerState, timeout: float = 10.0) -> None:
        """G5: modules, sinks, the default sink and every stream's sink are as before."""

        def differences() -> List[str]:
            after = self.server_state()
            found = []
            if after.default_sink != before.default_sink:
                found.append("default sink: %s -> %s" % (before.default_sink, after.default_sink))
            for label, was, now in (("module", before.modules, after.modules),
                                    ("sink", before.sinks, after.sinks)):
                found.extend("%s gone: %s" % (label, item) for item in was if item not in now)
                found.extend("%s added: %s" % (label, item) for item in now if item not in was)
            found.extend("stream not where it was: %s" % (stream,)
                         for stream in self._moved_streams(before, after))
            found.extend("afd module left behind: %s" % (module,)
                         for module in self.module_entries() if self.capture_sink in module[2])
            return found

        # Unloading a module and removing a stream are asynchronous on the server.
        deadline = time.monotonic() + timeout
        found = differences()
        while found and time.monotonic() < deadline:
            time.sleep(0.1)
            found = differences()
        self.assertEqual(found, [], "the audio server is not as it was before the capture")

    def stream_sink(self, name: str) -> Optional[str]:
        """Sink of the playback stream whose application name is `name`."""
        for _index, application, sink in self._streams():
            if application == name:
                return sink
        return None

    def other_streams_on(self, sink: str, name: str) -> List[Tuple[int, str, str]]:
        return [stream for stream in self._streams() if stream[2] == sink and stream[1] != name]

    def recorder_attached(self, source: str) -> bool:
        """Whether some client is recording `source` right now."""
        indexes = [int(item.get("index", -1)) for item in self.pactl_json("list", "sources")
                   if item.get("name") == source]
        if not indexes:
            return False
        return any(int(item.get("source", -2)) == indexes[0]
                   for item in self.pactl_json("list", "source-outputs"))

    def wait_recording(self, source: str, running: Any, timeout: float = 30) -> float:
        """Wait until afd's recorder is attached to `source`; return when that was seen."""
        self.wait_for(lambda: self.recorder_attached(source), timeout,
                      "a recorder on %s" % source, running)
        return time.monotonic()

    def tone_levels(self, audio: Audio, frequency: float) -> List[float]:
        """Amplitude of one tone in every channel, half a second into the program."""
        first = self.first_active_frame(audio)
        self.assertIsNotNone(first, "the recording is silent")
        start = int(first) + int(0.25 * RATE)
        count = int(0.5 * RATE)
        self.assertGreaterEqual(audio.frames - start, count, "not enough program to measure")
        return [_goertzel(audio.samples, audio.channels, channel, audio.rate, frequency, start, count)
                for channel in range(audio.channels)]

    # -- sinks and players of the test's own ---------------------------------------------

    def load_speakers(self, layout: str = "stereo") -> str:
        """A null sink standing in for the speakers; the default sink on the private server."""
        channels = formats.layout_channels(layout)
        proc = self.pactl(
            "load-module", "module-null-sink", "sink_name=" + self.speakers,
            "rate=%d" % RATE, "format=float32le", "channels=%d" % len(channels),
            "channel_map=" + ",".join(formats.ff_to_pulse_map(channels)),
        )
        if proc.returncode != 0:
            self.fail("cannot load the null sink: %s" % proc.stderr.strip())
        self._modules.append(int(proc.stdout.strip().splitlines()[-1]))
        self.wait_for(lambda: self.speakers in self.sink_names(), 10, "null sink %s" % self.speakers)
        if self.private:
            self._previous_default = self.default_sink()
            switched = self.pactl("set-default-sink", self.speakers)
            self.assertEqual(switched.returncode, 0, switched.stderr)
            self.wait_for(lambda: self.default_sink() == self.speakers, 10, "the default sink")
        return self.speakers

    def start_player(self, layout: str, lead: float, program: float, tail: float,
                     amplitude: float = 0.1, sink: Optional[str] = None) -> Player:
        """Play a gated one-tone-per-channel program into the test's speakers."""
        device = sink or self.speakers
        source = program_source(layout, lead, program, tail, amplitude=amplitude)
        log_path = self._log("player-" + layout)
        started = time.monotonic()
        process = subprocess.Popen(
            player_command(source, layout, self.base, device), env=self.tool_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._open(log_path),
            start_new_session=True,
        )
        self._procs.append(process)
        self._groups.append(process.pid)
        player = Player(self.base, device, layout, lead, started, process, log_path)
        self.wait_for(
            lambda: self.stream_sink(self.base) is not None or process.poll() is not None, 20,
            "the player's stream",
        )
        if process.poll() is not None:
            self.fail("the player exited %s\n%s" % (process.returncode, tail_text(log_path)))
        return player

    def assert_recording_before_program(self, player: Player, attached: float) -> None:
        """A recorder attached after the program began says nothing about afd's trimming."""
        margin = player.started + player.lead - attached
        if margin < 0.2:
            self.fail(
                "the recorder was attached %.2f s after the player started, too late for a "
                "program that begins after %.1f s: this host is too slow for the test"
                % (attached - player.started, player.lead)
            )

    def wait_player(self, player: Player, timeout: float = 60) -> None:
        try:
            returncode = player.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail("the player did not finish within %gs" % timeout)
        self.assertEqual(returncode, 0, "the player failed\n%s" % tail_text(player.log_path))

    def wait_stream_gone(self, name: str, timeout: float = 15) -> None:
        self.wait_for(lambda: self.stream_sink(name) is None, timeout, "stream %s to disappear" % name)

    # -- reading the result -------------------------------------------------------------

    def probe_audio(self, path: Path) -> Dict[str, Any]:
        proc = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,channels,channel_layout,sample_rate,bits_per_raw_sample,sample_fmt",
             "-of", "json", str(path)],
            env=self.tool_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, timeout=60,
        )
        if proc.returncode != 0:
            self.fail("ffprobe failed for %s: %s" % (path, proc.stderr.strip()))
        stream = (json.loads(proc.stdout).get("streams") or [{}])[0]
        return {
            "codec": str(stream.get("codec_name", "")),
            "channels": int(stream.get("channels") or 0),
            "layout": str(stream.get("channel_layout", "")),
            "rate": int(stream.get("sample_rate") or 0),
            "bits": int(stream.get("bits_per_raw_sample") or 0),
            "sample_fmt": str(stream.get("sample_fmt", "")),
        }

    def decode_audio(self, path: Path, channels: int) -> Audio:
        proc = subprocess.run(
            [FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
             "-f", "f32le", "-c:a", "pcm_f32le", "-"],
            env=self.tool_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=120,
        )
        if proc.returncode != 0:
            self.fail("ffmpeg cannot decode %s: %s" % (path, _as_text(proc.stderr).strip()))
        samples = array.array("f")
        samples.frombytes(proc.stdout)
        if sys.byteorder != "little":
            samples.byteswap()
        self.assertEqual(len(samples) % channels, 0, "decoded %s is not whole frames" % path)
        return Audio(rate=RATE, channels=channels, samples=samples)

    def render_reference(self, layout: str, lead: float, program: float, tail: float,
                         amplitude: float) -> Tuple[array.array, int, int, int]:
        """The program as the player sends it: (16-bit samples, channels, first frame, frames)."""
        channels = len(formats.layout_channels(layout))
        proc = subprocess.run(
            [FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi",
             "-i", program_source(layout, lead, program, tail, amplitude=amplitude),
             "-ar", str(RATE), "-ac", str(channels), "-f", "s16le", "-c:a", "pcm_s16le", "-"],
            env=self.tool_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=120,
        )
        if proc.returncode != 0:
            self.fail("cannot render the reference: %s" % _as_text(proc.stderr).strip())
        samples = array.array("h")
        samples.frombytes(proc.stdout)
        if sys.byteorder != "little":
            samples.byteswap()
        start = int(round(lead * RATE))
        count = int(round(program * RATE))
        self.assertGreaterEqual(len(samples) // channels, start + count)
        return samples, channels, start, count

    def read_manifest(self, path: Path) -> Dict[str, Any]:
        manifest_path = Path(str(path) + ".json")
        self.assertTrue(manifest_path.is_file(), "no manifest next to %s" % path)

        def no_constant(value: str) -> Any:
            raise ValueError("non-finite JSON constant %r" % value)

        data = json.loads(manifest_path.read_text(encoding="utf-8"), parse_constant=no_constant)
        self.assertEqual(data.get("schema"), contracts.MANIFEST_SCHEMA)
        for section in ("source", "capture", "trim", "analysis", "output"):
            self.assertIsInstance(data.get(section), dict, "manifest section %r" % section)
        return data

    def assert_capture(self, path: Path, layout: str, mode: str) -> Tuple[Audio, Dict[str, Any], Dict[str, Any]]:
        """A FLAC capture with exactly `layout`: (decoded audio, ffprobe facts, manifest)."""
        self.assertTrue(path.is_file(), "no output file %s" % path)
        probe = self.probe_audio(path)
        channels = formats.layout_channels(layout)
        self.assertEqual(probe["codec"], "flac")
        self.assertEqual(probe["rate"], RATE, "the sample rate was changed")
        self.assertEqual(probe["channels"], len(channels), "wrong channel count")
        # ffprobe spells the back layout "5.1" and the side layout "5.1(side)", like afd.
        self.assertEqual(probe["layout"], layout, "the file declares the wrong channel layout")
        self.assertIn(probe["bits"], (16, 24), "unexpected FLAC bit depth")
        manifest = self.read_manifest(path)
        output = manifest["output"]
        self.assertEqual(output.get("layout"), layout, "manifest output layout")
        self.assertEqual(output.get("rate"), RATE, "manifest output rate")
        self.assertEqual(output.get("bits"), probe["bits"], "manifest bit depth disagrees with the file")
        self.assertEqual(Path(str(output.get("path"))).name, path.name)
        self.assertEqual(manifest["analysis"].get("effective_layout"), layout,
                         "manifest effective layout")
        self.assertEqual(manifest["source"].get("mode"), mode, "manifest capture mode")
        self.assertIsInstance(manifest["source"].get("warnings"), list)
        self.assertIsInstance(manifest["capture"].get("warnings"), list)
        self.assertEqual(manifest["capture"].get("spec", {}).get("rate"), RATE)
        return self.decode_audio(path, len(channels)), probe, manifest

    @staticmethod
    def first_active_frame(audio: Audio, threshold: float = 1e-4) -> Optional[int]:
        channels = audio.channels
        samples = audio.samples
        for frame in range(audio.frames):
            base = frame * channels
            if max(abs(value) for value in samples[base:base + channels]) > threshold:
                return frame
        return None

    def assert_channel_isolation(self, audio: Audio, layout: str) -> None:
        """G2: every channel carries its own tone and none of the others above -60 dB."""
        frequencies = TONES[layout]
        names = formats.layout_channels(layout)
        self.assertEqual(audio.channels, len(frequencies))
        first = self.first_active_frame(audio)
        self.assertIsNotNone(first, "the recording is silent")
        start = int(first) + int(0.25 * RATE)
        count = int(0.5 * RATE)
        self.assertGreaterEqual(audio.frames - start, count, "not enough program to measure")
        for channel, name in enumerate(names):
            levels = [_goertzel(audio.samples, audio.channels, channel, audio.rate, frequency, start, count)
                      for frequency in frequencies]
            own = levels[channel]
            self.assertGreaterEqual(
                own, 0.05, "%s does not carry its %d Hz tone (amplitude %.5f)" % (
                    name, frequencies[channel], own))
            for other, level in enumerate(levels):
                if other != channel:
                    self.assertLess(
                        level / own, CROSSTALK_RATIO,
                        "%s carries the %d Hz tone of %s at %.1f dB (limit -60 dB)" % (
                            name, frequencies[other], names[other],
                            20.0 * math.log10(max(level / own, 1e-12))),
                    )

    def assert_program(self, audio: Audio, reference: Tuple[array.array, int, int, int],
                       tolerance_lsb: float) -> None:
        """G3 and G4: the output is the program, whole, within 10 ms, sample for sample.

        `tolerance_lsb` is in units of the player's 16-bit samples.
        """
        expected, channels, first, count = reference
        self.assertEqual(audio.channels, channels)
        limit = int(0.010 * RATE)
        self.assertLessEqual(abs(audio.frames - count), limit,
                             "the output is %d frames long, the program %d" % (audio.frames, count))

        def error_at(shift: int, frames: int) -> float:
            worst = 0.0
            for frame in range(frames):
                out = (shift + frame) * channels
                ref = (first + frame) * channels
                for channel in range(channels):
                    worst = max(worst, abs(audio.samples[out + channel] * 32768.0 - expected[ref + channel]))
            return worst

        # Where the program starts in the output: silence kept before it shifts it right. A
        # program whose start was cut off fits nowhere and fails the comparison below.
        window = min(count, 256)
        shifts = range(0, min(limit, audio.frames - window) + 1)
        self.assertTrue(len(shifts), "the output is too short to compare")
        shift = min(shifts, key=lambda candidate: error_at(candidate, window))
        self.assertGreaterEqual(audio.frames - shift, count,
                                "%d program frames are missing at the end" % (count - (audio.frames - shift)))
        worst = error_at(shift, count)
        self.assertLessEqual(
            worst, tolerance_lsb,
            "the program differs from what was played by %.3f LSB of 16 bits "
            "(%d frames of silence kept before it)" % (worst, shift),
        )

    # -- background worker --------------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        finished = self.cli(["status", "--json"], timeout=30)
        return json.loads(finished.stdout)

    def wait_status(self, expected: str, timeout: float = 20) -> Dict[str, Any]:
        return self.wait_for(
            lambda: (lambda value: value if value.get("state") == expected else None)(self.status()),
            timeout, "afd status %s" % expected,
        )

    # -- cleanup ------------------------------------------------------------------------

    def _quiet(self, command: Sequence[str]) -> None:
        try:
            subprocess.run(
                list(command), cwd=str(self.run_dir), env=self.env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def _runtime_pids(self) -> List[int]:
        """Processes that carry this test's AFD_RUNTIME_DIR: afd and what it started."""
        token = ("AFD_RUNTIME_DIR=" + str(self.runtime_dir)).encode("utf-8")
        pids = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                if token in (entry / "environ").read_bytes().split(b"\0"):
                    pids.append(int(entry.name))
            except OSError:
                continue
        return pids

    def _cleanup(self) -> None:
        for proc in reversed(self._procs):
            self._terminate(proc)
        if self._afd_used:
            self._quiet([sys.executable, "-m", "afd", "stop"])
            self._quiet([sys.executable, "-c", "from afd import server; server.repair()"])
        for pid in self._runtime_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self._previous_default:
            self._quiet([PACTL, "set-default-sink", self._previous_default])
        # Our own modules by index, then anything a failed repair left under afd's sink name.
        unload = list(self._modules)
        try:
            unload += [index for index, _name, argument in self.module_entries()
                       if index not in unload and self.capture_sink in argument]
        except AssertionError:
            pass
        for index in unload:
            self._quiet([PACTL, "unload-module", str(index)])
        for handle in self._handles:
            handle.close()
        if os.environ.get("AFD_KEEP_TEST_ARTIFACTS") != "1":
            shutil.rmtree(str(self.run_dir), ignore_errors=True)


def capture_args(command: str, target: Sequence[str], output: Path, *extra: str) -> List[str]:
    """`afd record|run|start` arguments for a FLAC capture with a JSON summary."""
    return [command] + list(target) + list(extra) + ["--codec", "flac", "-o", str(output), "--json"]
