"""Conformance tests for the hermetic pactl mock itself.

These exercise the verbs and output shapes `afd.server` relies on without importing afd.  Run
directly (`python3 tests/server/mock/test_mock_pactl.py`) or through unittest discovery; the
lifecycle tests use the same fixture for real routing assertions.
"""
from __future__ import annotations

import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

MOCK_DIR = Path(__file__).resolve().parent
if str(MOCK_DIR) not in sys.path:
    sys.path.insert(0, str(MOCK_DIR))

import mock_state as ms  # noqa: E402

PACTL = str(MOCK_DIR / "pactl")
# How long to wait for something that has to happen; it never decides an outcome.
PATIENCE_S = 180.0


class MockPactlTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="afd-mock-pactl-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_path = self.tmp / "pactl.json"
        self.env = {"AFD_MOCK_STATE": str(self.state_path)}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        state = ms.new_state(default_sink="speakers")
        ms.add_sink(state, ms.make_sink(
            10, "speakers", format="s16le", properties={"device.description": "Desk speakers"}))
        ms.add_sink(state, ms.make_sink(11, "headphones"))
        ms.add_stream(state, ms.make_stream(
            20, "speakers", format="s16le", app_name="Alpha Player",
            app_binary="alpha-player", pid=4242, media_name="Alpha Track"))
        ms.add_module(state, ms.make_module(900, "module-loopback",
                                            "source=user.monitor sink=speakers"))
        ms.write_state(self.state_path, state)

    def pactl(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        completed = subprocess.run(
            [PACTL, *args], env=dict(os.environ), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, timeout=PATIENCE_S)
        if check:
            self.assertEqual(completed.returncode, 0,
                             "pactl %r failed: %s" % (args, completed.stderr))
        return completed

    def pactl_json(self, *args: str):
        import json
        return json.loads(self.pactl(*args).stdout)

    def state(self):
        return ms.read_state(self.state_path)

    def test_info_default_sink_and_json_shapes(self) -> None:
        info = self.pactl_json("-f", "json", "info")
        self.assertEqual(info["default_sink_name"], "speakers")
        self.assertEqual(info["default_sample_specification"], "float32le 2ch 48000Hz")
        text_info = self.pactl("info").stdout
        self.assertIn("Default Sink: speakers", text_info)
        self.assertEqual(self.pactl("get-default-sink").stdout.strip(), "speakers")
        sinks = self.pactl_json("-f", "json", "list", "sinks")
        self.assertEqual([sink["name"] for sink in sinks], ["speakers", "headphones"])
        speakers = sinks[0]
        self.assertEqual(speakers["sample_specification"], "s16le 2ch 48000Hz")
        self.assertEqual(speakers["channel_map"], "front-left,front-right")
        self.assertEqual(speakers["monitor_source"], "speakers.monitor")
        streams = self.pactl_json("-f", "json", "list", "sink-inputs")
        self.assertEqual(streams[0]["sink"], 10)
        self.assertEqual(streams[0]["properties"]["application.name"], "Alpha Player")
        self.assertEqual(streams[0]["properties"]["application.process.id"], "4242")
        sources = self.pactl_json("-f", "json", "list", "sources")
        self.assertIn("speakers.monitor", [source["name"] for source in sources])

    def test_null_sink_loopback_move_and_unload(self) -> None:
        loaded = self.pactl(
            "load-module", "module-null-sink", "sink_name=capture", "rate=44100",
            "channels=2", "channel_map=front-left,front-right",
            "sink_properties=device.description=Capture")
        module_id = int(loaded.stdout.strip())
        sinks = self.pactl_json("-f", "json", "list", "sinks")
        capture = [sink for sink in sinks if sink["name"] == "capture"][0]
        self.assertEqual(capture["sample_specification"], "float32le 2ch 44100Hz")
        self.assertEqual(capture["channel_map"], "front-left,front-right")
        self.assertEqual(capture["monitor_source"], "capture.monitor")
        self.assertEqual(capture["description"], "Capture")
        modules = self.pactl_json("-f", "json", "list", "short", "modules")
        loaded_module = [module for module in modules if module["index"] == module_id][0]
        self.assertEqual(loaded_module["name"], "module-null-sink")
        self.assertIn("sink_name=capture", loaded_module["argument"])
        short_text = self.pactl("list", "short", "modules").stdout
        self.assertIn("%d\tmodule-null-sink\tsink_name=capture" % module_id, short_text)
        loop_id = int(self.pactl(
            "load-module", "module-loopback", "source=capture.monitor", "sink=speakers",
            "latency_msec=1").stdout.strip())
        self.assertEqual(self.pactl(
            "move-sink-input", "20", "capture").stdout, "")
        streams = self.pactl_json("-f", "json", "list", "sink-inputs")
        self.assertEqual(streams[0]["sink"], capture["index"])
        self.pactl("set-default-sink", "headphones")
        self.assertEqual(self.pactl("get-default-sink").stdout.strip(), "headphones")
        self.pactl("unload-module", str(loop_id))
        self.pactl("unload-module", str(module_id))
        names = [sink["name"] for sink in self.pactl_json("-f", "json", "list", "sinks")]
        self.assertNotIn("capture", names)
        module_names = [module["name"] for module in self.pactl_json(
            "-f", "json", "list", "short", "modules")]
        self.assertNotIn("module-null-sink", module_names)

    def test_failures_on_missing_targets_leave_state_alone(self) -> None:
        baseline = ms.snapshot(self.state_path)
        cases = [
            ("move-sink-input", "999", "speakers"),
            ("move-sink-input", "20", "missing-sink"),
            ("set-default-sink", "missing-sink"),
            ("unload-module", "4242"),
            ("load-module", "module-loopback", "source=missing.monitor", "sink=speakers"),
        ]
        for args in cases:
            completed = self.pactl(*args, check=False)
            self.assertNotEqual(completed.returncode, 0, args)
            self.assertIn("Failure:", completed.stderr, args)
            self.assertEqual(ms.snapshot(self.state_path), baseline, args)

    def test_text_output_quotes_property_values(self) -> None:
        sinks = self.pactl("list", "sinks").stdout
        self.assertIn("\tProperties:", sinks)
        self.assertIn('\t\tdevice.description = "Desk speakers"', sinks)
        streams = self.pactl("list", "sink-inputs").stdout
        self.assertIn('\t\tapplication.name = "Alpha Player"', streams)
        self.assertIn("\tSink: 10", streams)
        modules = self.pactl("list", "short", "modules").stdout
        self.assertIn("900\tmodule-loopback\tsource=user.monitor sink=speakers", modules)
        sources = self.pactl("list", "sources").stdout
        self.assertIn("Source #", sources)

    def test_subscribe_blocks_and_reports_state_changes(self) -> None:
        marker = self.tmp / "subscribe.ready"
        environment = dict(os.environ)
        environment["AFD_MOCK_SUBSCRIBE_MARKER"] = str(marker)
        process = subprocess.Popen(
            [PACTL, "subscribe"], env=environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._stop, process)
        deadline = time.monotonic() + PATIENCE_S
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline, "subscribe did not start")
            self.assertIsNone(process.poll(), "subscribe exited early")
            time.sleep(0.01)
        self.pactl("set-default-sink", "headphones")
        server_line = self._readline(process, PATIENCE_S)
        self.assertIn("Event 'change' on server #0", server_line)
        self.pactl("move-sink-input", "20", "headphones")
        stream_line = self._readline(process, PATIENCE_S)
        self.assertIn("Event 'change' on sink-input #20", stream_line)
        process.terminate()
        self.assertEqual(process.wait(timeout=PATIENCE_S), 0)

    def test_unlinked_stream_is_linked_by_listings_not_by_time(self) -> None:
        def add(state):
            ms.add_stream(state, ms.make_stream(30, None, links_to="headphones",
                                                links_after_listings=2))
            ms.add_stream(state, ms.make_stream(31, None, links_after_listings=0))
            ms.add_stream(state, ms.make_stream(32, None))

        ms.update_state(self.state_path, add)
        headphones = 11
        seen = []
        for _ in range(4):
            streams = {item["index"]: item["sink"]
                       for item in self.pactl_json("-f", "json", "list", "sink-inputs")}
            seen.append((streams[30], streams[31], streams[32]))
        unlinked = 4294967295
        self.assertEqual(seen, [(unlinked, 10, unlinked), (unlinked, 10, unlinked),
                                (headphones, 10, unlinked), (headphones, 10, unlinked)])
        self.assertIn("\tSink: %d" % unlinked, self.pactl("list", "sink-inputs").stdout)

    @staticmethod
    def _readline(process: subprocess.Popen, timeout: float) -> str:
        ready, _, _ = select.select([process.stdout], [], [], timeout)
        if not ready:
            raise AssertionError("subscribe produced no event within %.1fs" % timeout)
        line = process.stdout.readline()
        if not line:
            raise AssertionError("subscribe closed its output")
        return line

    @staticmethod
    def _stop(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=PATIENCE_S)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


if __name__ == "__main__":
    unittest.main()
