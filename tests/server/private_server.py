"""A PipeWire graph of the test run's own, for the live tests of afd.server.

`pipewire`, `wireplumber` and `pipewire-pulse` run in a private runtime directory with every
hardware monitor switched off and no session bus. Nothing a test does there can reach the
audio of the desktop it runs on: a stream that a routing bug sends to "the default sink"
lands on a null sink, not on somebody's speakers. Tests are therefore free to set the default
sink and to provoke routing races on purpose.

`AFD_LIVE_SERVER=session` makes the live tests use the caller's own server instead, under the
rules of docs/CONTRACT.md. Tests that need the private graph are skipped there.
"""
from __future__ import annotations

import atexit
import ctypes
import os
import shutil
import signal
import subprocess
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from afd import contracts
from tests.scratch import scratch_root

SERVER_MODE = os.environ.get("AFD_LIVE_SERVER") or "private"

# WirePlumber 0.5 reads the profile, 0.4 the Lua settings; each ignores the other's file. The
# Lua files run in name order, so these must sort before the stock 90-enable-all.lua that acts
# on them. 0.4 also exits when a module it loads finds no session bus: the two that need one
# (device reservation, the Flatpak portal) are switched off.
NO_HARDWARE = {
    "wireplumber.conf.d/90-no-hardware.conf": """\
wireplumber.profiles = {
  main = {
    hardware.audio = disabled
    hardware.bluetooth = disabled
    hardware.video-capture = disabled
  }
}
""",
    "main.lua.d/80-no-hardware.lua": """\
alsa_monitor.enabled = false
v4l2_monitor.enabled = false
libcamera_monitor.enabled = false
alsa_monitor.properties["alsa.reserve"] = false
default_access.properties["enable-flatpak-portal"] = false
""",
    "bluetooth.lua.d/80-no-hardware.lua": """\
bluez_monitor.enabled = false
bluez_midi_monitor.enabled = false
""",
}
# Variables that would point a client at the desktop's server past the private one.
_FOREIGN = ("PIPEWIRE_REMOTE", "PULSE_SINK", "PULSE_SOURCE", "PULSE_COOKIE", "PULSE_CONFIG")


def _stop_with_parent() -> None:
    # PR_SET_PDEATHSIG: a test run killed outright must not leave its daemons behind.
    ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)


class PrivateServer:
    DAEMONS = ("pipewire", "wireplumber", "pipewire-pulse")
    # The graph's own stand-in for "the speakers". Without it the default sink would be
    # whichever null sink a test loaded last, and pipewire-pulse's placeholder sink comes
    # and goes with them.
    DEFAULT_SINK = "afd_t_private_default"

    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = root / "rt"
        self._processes: List[subprocess.Popen] = []
        self._logs: List[Any] = []
        self._saved: Optional[Dict[str, Optional[str]]] = None

    def environment(self) -> Dict[str, str]:
        """What points pactl, ffmpeg, the PipeWire tools and afd at this server, and only it."""
        return {
            "XDG_RUNTIME_DIR": str(self.runtime),
            "PIPEWIRE_RUNTIME_DIR": str(self.runtime),
            "PULSE_SERVER": "unix:%s" % (self.runtime / "pulse" / "native"),
            "PULSE_RUNTIME_PATH": str(self.runtime / "pulse"),
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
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
                "server instead" % ", ".join(missing))
        socket_path = self.runtime / "pulse" / "native"
        if len(str(socket_path)) > 100:
            raise unittest.SkipTest("scratch path too long for a unix socket: %s" % socket_path)
        for name in ("rt", "home", "state", "cache"):
            (self.root / name).mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, text in NO_HARDWARE.items():
            path = self.root / "config" / "wireplumber" / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(text, encoding="ascii")
        try:
            self._spawn("pipewire")
            self._wait(lambda: (self.runtime / "pipewire-0").exists(), "the pipewire socket")
            self._spawn("wireplumber")
            self._spawn("pipewire-pulse")
            self._wait(socket_path.exists, "the pulse socket")
            self._wait(self._has_default_sink, "a default sink")
            cards = self.pactl("list", "short", "cards")
            if cards is None or cards.strip():
                raise unittest.SkipTest(
                    "the private test server sees hardware devices; refusing to run on it: %r"
                    % cards)
            self.pactl("load-module", "module-null-sink", "sink_name=" + self.DEFAULT_SINK,
                       "rate=48000", "channels=2")
            self.pactl("set-default-sink", self.DEFAULT_SINK)
            self._wait(lambda: (self.pactl("get-default-sink") or "").strip() == self.DEFAULT_SINK,
                       "its own default sink")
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

    def pactl(self, *args: str) -> Optional[str]:
        """Output of pactl against this server, None when the command failed."""
        env = dict(self._daemon_environment(), PULSE_SERVER=self.environment()["PULSE_SERVER"])
        try:
            completed = subprocess.run(
                [contracts.tool("pactl")] + list(args), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return completed.stdout if completed.returncode == 0 else None

    def _has_default_sink(self) -> bool:
        name = (self.pactl("get-default-sink") or "").strip()
        return bool(name) and not name.startswith("@")

    def _wait(self, ready: Callable[[], bool], what: str, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready():
                return
            dead = [process.args[0] for process in self._processes if process.poll() is not None]
            if dead:
                raise unittest.SkipTest(
                    "private test server: %s exited (logs in %s)" % (dead[0], self.root))
            time.sleep(0.05)
        raise unittest.SkipTest(
            "private test server: no %s after %gs (logs in %s)" % (what, timeout, self.root))

    def enter(self) -> None:
        """Point this process, and every tool it starts from now on, at this server."""
        if self._saved is not None:
            return
        target: Dict[str, Optional[str]] = dict(self.environment())
        target.update({name: None for name in _FOREIGN})
        self._saved = {name: os.environ.get(name) for name in target}
        for name, value in target.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def leave(self) -> None:
        if self._saved is None:
            return
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self._saved = None

    def stop(self) -> None:
        self.leave()
        for process in reversed(self._processes):
            if process.poll() is None:
                process.terminate()
        for process in self._processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self._processes = []
        for log in self._logs:
            log.close()
        self._logs = []
        if os.environ.get("AFD_KEEP_TEST_ARTIFACTS") != "1":
            shutil.rmtree(str(self.root), ignore_errors=True)


_server: Optional[PrivateServer] = None


def private_server() -> PrivateServer:
    """The run's private server, started on first use and stopped when the run ends."""
    global _server
    if _server is None:
        server = PrivateServer(scratch_root("server-live") / ("pw-%d" % os.getpid()))
        server.start()
        atexit.register(server.stop)
        _server = server
    return _server
