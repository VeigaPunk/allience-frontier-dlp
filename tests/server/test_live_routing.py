"""Live routing races of afd.server, on a private PipeWire graph only.

A playback stream exists for a few milliseconds before the session manager links it to a
sink. A tap that waits for a stream, or follows new ones, meets it in exactly that state.
These tests start a player while a tap is waiting or following, many times over, and check
that the stream's real sink is what the tap journals and what `close()` returns it to.

The player's sink is deliberately not the default sink: a stream restored to "the default"
is then on the wrong sink and the test sees it. Both are null sinks of a graph that exists
only for this test run (see private_server.py), so nothing here can reach real speakers.
A graph fixed at one default sink is also what makes the check meaningful: these tests are
skipped with `AFD_LIVE_SERVER=session`.

    AFD_LIVE=1 python3 -m unittest tests.server.test_live_routing -v

`AFD_LIVE_RACE_ROUNDS` sets the rounds per test (default 40).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from afd import contracts
from tests.scratch import scratch_root
from tests.server.private_server import SERVER_MODE, private_server

LIVE = os.environ.get("AFD_LIVE") == "1"
ROUNDS = int(os.environ.get("AFD_LIVE_RACE_ROUNDS") or 40)


@unittest.skipUnless(LIVE, "live audio-server tests: set AFD_LIVE=1")
@unittest.skipUnless(SERVER_MODE == "private",
                     "sets the default sink; runs on the private test server only")
class OriginRaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.graph = private_server()
        cls.graph.enter()
        cls.addClassCleanup(cls.graph.leave)
        import afd.server
        cls.server = afd.server
        cls.uid = uuid.uuid4().hex[:8]
        cls.origin = "afd_t_server_route_out_" + cls.uid
        loaded = cls.graph.pactl("load-module", "module-null-sink", "sink_name=" + cls.origin,
                                 "rate=48000", "channels=2")
        if loaded is None:
            raise AssertionError("cannot create the null sink %s" % cls.origin)
        cls.addClassCleanup(cls.graph.pactl, "unload-module", loaded.strip())
        default = (cls.graph.pactl("get-default-sink") or "").strip()
        if default != cls.graph.DEFAULT_SINK:
            raise AssertionError("the private graph's default sink is %r" % default)

    def setUp(self) -> None:
        self.runtime = tempfile.mkdtemp(prefix="route-", dir=str(scratch_root("server-live")))
        self.addCleanup(shutil.rmtree, self.runtime, True)
        patcher = mock.patch.dict(os.environ, {
            "AFD_SINK_NAME": "afd_t_server_route_cap_" + self.uid,
            "AFD_RUNTIME_DIR": str(self.runtime),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._repair)
        self.failures: List[str] = []

    def _repair(self) -> None:
        try:
            self.server.repair()
        except Exception:
            pass

    def _player(self, name: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [contracts.tool("ffmpeg"), "-nostdin", "-v", "error", "-re", "-f", "lavfi",
             "-i", "anullsrc=r=48000:cl=stereo", "-t", "30", "-f", "pulse",
             "-device", self.origin, "-name", name, "-stream_name", name, "x"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._end, process)
        return process

    @staticmethod
    def _end(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    def _sink_of(self, name: str) -> Optional[str]:
        for stream in self.server.list_streams():
            if stream.app_name == name:
                return stream.sink_name
        return None

    def _await_sink(self, name: str, sink: str, timeout: float = 3.0) -> Optional[str]:
        deadline = time.monotonic() + timeout
        while True:
            found = self._sink_of(name)
            if found == sink or time.monotonic() > deadline:
                return found
            time.sleep(0.03)

    def _journaled_origins(self) -> Dict[str, Any]:
        journal = json.loads((Path(self.runtime) / "tap.json").read_text(encoding="utf-8"))
        return {index: entry.get("origin") for index, entry in journal["streams"].items()}

    def _check(self, round_number: int, names: List[str], tap: Any) -> None:
        """One round's verdict: journaled origins, then placement after close()."""
        by_name = {stream.app_name: str(stream.index) for stream in tap.streams()}
        origins = self._journaled_origins()
        report = tap.close()
        for name in names:
            origin = origins.get(by_name.get(name, ""))
            final = self._await_sink(name, self.origin)
            if origin != self.origin or final != self.origin or report.warnings:
                self.failures.append(
                    "round %d: %s journaled origin %r, ended on %r, warnings %r"
                    % (round_number, name, origin, final, report.warnings))

    def _verdict(self) -> None:
        self.assertEqual(self.failures, [], "%d of %d rounds lost the stream's own sink"
                         % (len(self.failures), ROUNDS))

    def test_stream_that_starts_while_the_tap_waits_returns_to_its_own_sink(self) -> None:
        for number in range(ROUNDS):
            name = "afd_t_server_wait_%s_%d" % (self.uid, number)
            box: Dict[str, Any] = {}

            def open_tap() -> None:
                try:
                    box["tap"] = self.server.open_tap(contracts.TapRequest(
                        mode="isolate", selectors=(name,), wait_s=15.0, listen=False))
                except Exception as exc:
                    box["error"] = exc

            thread = threading.Thread(target=open_tap)
            thread.start()
            time.sleep(0.3)    # the tap is waiting for its first stream by now
            player = self._player(name)
            thread.join(20.0)
            self.assertIn("tap", box, "round %d: open_tap failed: %r" % (number, box.get("error")))
            self._check(number, [name], box["tap"])
            self._end(player)
        self._verdict()

    def test_stream_that_starts_while_the_tap_follows_returns_to_its_own_sink(self) -> None:
        for number in range(ROUNDS):
            prefix = "afd_t_server_follow_%s_%d_" % (self.uid, number)
            first = self._player(prefix + "a")
            self.assertEqual(self._await_sink(prefix + "a", self.origin), self.origin)
            tap = self.server.open_tap(contracts.TapRequest(
                mode="isolate", selectors=(prefix,), listen=False, follow=True))
            self.addCleanup(tap.close)
            second = self._player(prefix + "b")
            deadline = time.monotonic() + 10.0
            while prefix + "b" not in [stream.app_name for stream in tap.streams()]:
                self.assertLess(time.monotonic(), deadline,
                                "round %d: the tap never followed the second stream" % number)
                time.sleep(0.02)
            self._check(number, [prefix + "a", prefix + "b"], tap)
            self._end(first)
            self._end(second)
        self._verdict()


if __name__ == "__main__":
    unittest.main()
