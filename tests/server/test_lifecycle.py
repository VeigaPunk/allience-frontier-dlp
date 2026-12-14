"""Hermetic lifecycle tests for afd.server routing and crash repair.

Every test runs against tests/server/mock/pactl, selected through AFD_PACTL.  The mock
persists PulseAudio state in $AFD_MOCK_STATE, so this process can observe every placement
change without a real audio server.  A child process (tests/server/mock/lifecycle_child.py)
opens a real tap and is SIGKILLed to produce a crash journal that repair() must clean up
without a Tap handle.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SERVER_TESTS = Path(__file__).resolve().parent
MOCK_DIR = SERVER_TESTS / "mock"
if str(MOCK_DIR) not in sys.path:
    sys.path.insert(0, str(MOCK_DIR))

import mock_state as ms  # noqa: E402

import afd.formats as formats  # noqa: E402
import afd.server as server  # noqa: E402
from afd.contracts import Busy, TapRequest  # noqa: E402

PACTL = MOCK_DIR / "pactl"
CHILD = MOCK_DIR / "lifecycle_child.py"
CAPTURE_SINK = "afd_sink_lifecycle"


def safe_close(tap) -> None:
    try:
        tap.close()
    except Exception:
        pass


class ServerLifecycleCase(unittest.TestCase):
    """Shared fixture: two sinks, two playback streams and one foreign loopback module."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="afd-server-lifecycle-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_path = self.tmp / "pactl.json"
        self.runtime = self.tmp / "runtime"
        self.environment = {
            "AFD_PACTL": str(PACTL),
            "AFD_MOCK_STATE": str(self.state_path),
            "AFD_RUNTIME_DIR": str(self.runtime),
            "AFD_SINK_NAME": CAPTURE_SINK,
        }
        patcher = mock.patch.dict(os.environ, self.environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_base_state()
        self.addCleanup(self._kill_leftover_children)
        self._children = []

    # --- fixture -------------------------------------------------------------------------

    def write_base_state(self) -> None:
        state = ms.new_state(default_sink="speakers")
        ms.add_sink(state, ms.make_sink(
            10, "speakers", format="s16le", rate=48000,
            channel_map=("front-left", "front-right"),
            properties={"device.description": "Desk speakers"}))
        ms.add_sink(state, ms.make_sink(
            11, "headphones", format="float32le", rate=48000,
            channel_map=("front-left", "front-right")))
        ms.add_stream(state, ms.make_stream(
            20, "speakers", format="s16le", rate=48000,
            channel_map=("front-left", "front-right"),
            app_name="Alpha Player", app_binary="alpha-player", pid=4242,
            media_name="Alpha Track"))
        ms.add_stream(state, ms.make_stream(
            21, "headphones", format="float32le", rate=48000,
            channel_map=("front-left", "front-right"),
            app_name="Beta Player", app_binary="beta-player", pid=4243,
            media_name="Beta Track"))
        ms.add_module(state, ms.make_module(
            900, "module-loopback", "source=user.monitor sink=speakers"))
        ms.write_state(self.state_path, state)

    def snapshot(self) -> Dict[str, Any]:
        return ms.snapshot(self.state_path)

    def pactl(self, *args: str) -> subprocess.CompletedProcess:
        completed = subprocess.run(
            [str(PACTL), *args], env=dict(os.environ), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0,
                         "pactl %r failed: %s" % (args, completed.stderr))
        return completed

    def update_state(self, mutator) -> None:
        state = ms.read_state(self.state_path)
        mutator(state)
        ms.write_state(self.state_path, state)

    def open_tap(self, request: TapRequest):
        tap = server.open_tap(request)
        self.addCleanup(safe_close, tap)
        return tap

    def assert_restored(self, before: Dict[str, Any], after: Dict[str, Any]) -> None:
        self.assertEqual(after["modules"], before["modules"], "modules changed")
        self.assertEqual(after["default_sink"], before["default_sink"], "default sink changed")
        self.assertEqual(after["sinks"], before["sinks"], "sinks changed")
        self.assertEqual(after["sources"], before["sources"], "sources changed")
        self.assertEqual(after["streams"], before["streams"], "stream placement changed")

    def afd_null_sink_args(self, snap: Dict[str, Any]) -> Dict[str, str]:
        for name, argument in snap["modules"]:
            if name != "module-null-sink":
                continue
            pairs = ms.module_argument_tokens(argument)
            if pairs.get("sink_name") == CAPTURE_SINK:
                return pairs
        self.fail("afd loaded no module-null-sink for %r; modules: %r"
                  % (CAPTURE_SINK, snap["modules"]))

    # --- child process -------------------------------------------------------------------

    def spawn_child(self, **request: Any) -> subprocess.Popen:
        environment = dict(os.environ)
        existing = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            str(ROOT) + os.pathsep + existing if existing else str(ROOT))
        environment["AFD_CHILD_ROOT"] = str(ROOT)
        environment["AFD_CHILD_REQUEST"] = json.dumps(request)
        process = subprocess.Popen(
            [sys.executable, str(CHILD)], cwd=str(ROOT), env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        self._children.append(process)
        return process

    def wait_child_ready(self, process: subprocess.Popen) -> Dict[str, Any]:
        ready, _, _ = select.select([process.stdout], [], [], 20.0)
        if not ready:
            process.kill()
            _, stderr = process.communicate(timeout=10)
            self.fail("child tap did not become ready; stderr:\n%s" % stderr)
        line = process.stdout.readline()
        if not line:
            process.kill()
            _, stderr = process.communicate(timeout=10)
            self.fail("child exited before opening the tap; stderr:\n%s" % stderr)
        try:
            payload = json.loads(line)
        except ValueError:
            self.fail("child printed unexpected readiness line: %r" % line)
        return payload

    def kill_child(self, process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def _kill_leftover_children(self) -> None:
        for process in self._children:
            try:
                self.kill_child(process)
            except Exception:
                pass
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def rewrite_journal_owner_pid(self, old_pid: int) -> bool:
        """Point the journal owner at a live pid while keeping the recorded start time.

        A correct state() must still call the journal stale: pid alone is not identity.
        """
        journal = self.runtime / "tap.json"
        if not journal.is_file():
            return False
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        changed = {"count": 0}

        def visit(node):
            if isinstance(node, dict):
                if node.get("pid") == old_pid:
                    node["pid"] = os.getpid()
                    changed["count"] += 1
                for value in node.values():
                    visit(value)
            elif isinstance(node, list):
                for value in node:
                    visit(value)

        visit(data)
        if not changed["count"]:
            return False
        journal.write_text(json.dumps(data), encoding="utf-8")
        return True

    # --- tests ---------------------------------------------------------------------------

    def test_isolate_open_moves_one_stream_and_close_restores_everything(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", listen=True,
            follow=False))
        during = self.snapshot()

        capture = during["sinks"][CAPTURE_SINK]
        self.assertEqual(during["default_sink"], before["default_sink"])
        self.assertEqual(during["streams"][20]["sink"], CAPTURE_SINK)
        self.assertEqual(during["streams"][21]["sink"], "headphones")
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.sink_name, CAPTURE_SINK)
        self.assertEqual(tap.source, capture["monitor_source"])
        self.assertEqual(
            (tap.spec.format, tap.spec.rate, tap.spec.channels), capture["spec"])
        self.assertEqual(tap.channels, formats.pulse_map_to_ff(capture["channel_map"]))

        # The capture sink mirrors the program: same rate, channels and positions.
        self.assertEqual(tap.spec.rate, before["streams"][20]["spec"][1])
        self.assertEqual(tap.spec.channels, before["streams"][20]["spec"][2])
        self.assertEqual(capture["channel_map"], before["streams"][20]["channel_map"])

        args = self.afd_null_sink_args(during)
        self.assertEqual(int(args["rate"]), tap.spec.rate)
        self.assertEqual(int(args["channels"]), tap.spec.channels)
        self.assertEqual(tuple(args["channel_map"].split(",")), capture["channel_map"])
        self.assertGreater(len(during["modules"]), len(before["modules"]))

        report = tap.close()
        after = self.snapshot()
        self.assert_restored(before, after)
        self.assertEqual(report.streams_restored, 1)
        self.assertGreaterEqual(report.modules_unloaded, 1)

        # close() is idempotent: no further server changes and the same report.
        second = tap.close()
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(second, report)

    def test_native_pulseaudio_preserves_sample_formats(self) -> None:
        def native_pulseaudio(state):
            state["server"]["name"] = "PulseAudio"
            ms.add_sink(state, ms.make_sink(
                12, "integer32", format="s32le", rate=96000,
                channel_map=("front-left", "front-right")))

        self.update_state(native_pulseaudio)
        monitor = self.open_tap(TapRequest(mode="monitor", sink="integer32"))
        self.assertEqual(monitor.spec.format, "s32le")
        self.assertEqual(monitor.spec.rate, 96000)
        monitor.close()

        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", listen=False,
            follow=False))
        self.assertEqual(tap.spec.format, "s16le")
        self.assertEqual(self.afd_null_sink_args(self.snapshot())["format"], "s16le")
        tap.close()

    def test_close_verifies_placement_after_pipewire_rehoming(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("beta",), sink="speakers", listen=True,
            follow=False))
        self.assertEqual(self.snapshot()["streams"][21]["sink"], CAPTURE_SINK)
        with mock.patch.dict(os.environ, {"AFD_MOCK_REHOME_ON_UNLOAD": "21"}):
            report = tap.close()
        after = self.snapshot()
        self.assert_restored(before, after)
        self.assertEqual(after["streams"][21]["sink"], "headphones")
        self.assertEqual(report.streams_restored, 1)
        self.assertEqual(report.warnings, ())

    def test_isolate_close_puts_streams_back_by_name_not_index(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("21",), sink="speakers", listen=True,
            follow=False))
        self.assertEqual(self.snapshot()["streams"][21]["sink"], CAPTURE_SINK)

        # The origin sink disappears and comes back under the same name with a new index.
        def recreate(state):
            ms.remove_sink(state, "headphones")
            ms.add_sink(state, ms.make_sink(
                77, "headphones", format="float32le", rate=48000,
                channel_map=("front-left", "front-right")))

        self.update_state(recreate)
        recreated = self.snapshot()
        self.assertEqual(recreated["streams"][21]["sink"], CAPTURE_SINK)
        self.assertEqual(recreated["sinks"]["headphones"]["index"], 77)

        tap.close()
        after = self.snapshot()
        self.assertEqual(after["streams"][21]["sink"], "headphones")
        self.assertEqual(after["sinks"]["headphones"]["index"], 77)
        self.assertEqual(after["modules"], before["modules"])
        self.assertEqual(after["default_sink"], before["default_sink"])
        for name, sink in before["sinks"].items():
            self.assertEqual(after["sinks"][name]["spec"], sink["spec"])
            self.assertEqual(after["sinks"][name]["channel_map"], sink["channel_map"])

    def test_isolate_close_falls_back_to_default_when_origin_is_gone(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", listen=True,
            follow=False))

        # The origin sink vanishes while the capture runs; the server's default survives.
        def drop_origin(state):
            ms.remove_sink(state, "speakers")
            state["server"]["default_sink"] = "headphones"

        self.update_state(drop_origin)
        self.assertEqual(self.snapshot()["streams"][20]["sink"], CAPTURE_SINK)

        tap.close()
        after = self.snapshot()
        self.assertNotIn("speakers", after["sinks"])
        self.assertNotIn(CAPTURE_SINK, after["sinks"])
        self.assertEqual(after["default_sink"], "headphones")
        self.assertEqual(after["streams"][20]["sink"], "headphones")
        self.assertEqual(after["streams"][21]["sink"], "headphones")
        self.assertEqual(after["modules"], before["modules"])

    def test_system_mode_restores_default_and_keeps_a_user_change_made_meanwhile(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        during = self.snapshot()
        self.assertEqual(during["default_sink"], CAPTURE_SINK)
        self.assertEqual(tap.sink_name, CAPTURE_SINK)
        self.assertEqual(during["streams"][20]["sink"], CAPTURE_SINK)
        self.assertEqual(during["streams"][21]["sink"], CAPTURE_SINK)

        report = tap.close()
        after = self.snapshot()
        self.assert_restored(before, after)
        self.assertTrue(report.default_sink_restored)

        # The user changes the default while a second system tap is open.  close() must
        # restore stream routing but leave the user's chosen default alone.
        second = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.assertEqual(self.snapshot()["default_sink"], CAPTURE_SINK)
        self.pactl("set-default-sink", "headphones")
        second_report = second.close()
        after_second = self.snapshot()
        self.assertEqual(after_second["default_sink"], "headphones")
        self.assertEqual(after_second["streams"][20]["sink"], "speakers")
        self.assertEqual(after_second["streams"][21]["sink"], "headphones")
        self.assertEqual(after_second["modules"], before["modules"])
        self.assertEqual(after_second["sinks"], before["sinks"])
        self.assertFalse(second_report.default_sink_restored)

    def test_second_open_tap_is_busy_and_reports_active(self) -> None:
        self.assertEqual(server.state(), "inactive")
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", listen=False,
            follow=False))
        self.assertEqual(server.state(), "active")
        with self.assertRaises(Busy):
            server.open_tap(TapRequest(mode="isolate", selectors=("beta",), sink="speakers",
                                       follow=False))
        # The failed open must not have moved the second stream.
        self.assertEqual(self.snapshot()["streams"][21]["sink"], "headphones")

        tap.close()
        self.assertEqual(server.state(), "inactive")
        again = self.open_tap(TapRequest(
            mode="isolate", selectors=("beta",), sink="headphones", listen=False,
            follow=False))
        self.assertEqual(self.snapshot()["streams"][21]["sink"], CAPTURE_SINK)
        self.assertEqual(server.state(), "active")
        again.close()
        self.assertEqual(server.state(), "inactive")

    def test_sigkill_leaves_stale_journal_and_repair_restores_without_handle(self) -> None:
        before = self.snapshot()
        child = self.spawn_child(mode="isolate", selectors=["alpha"], sink="speakers",
                                 listen=True, follow=False)
        ready = self.wait_child_ready(child)
        self.assertEqual(ready["mode"], "isolate")
        self.assertEqual(ready["sink_name"], CAPTURE_SINK)
        self.assertEqual(server.state(), "active")
        with self.assertRaises(Busy):
            server.open_tap(TapRequest(mode="isolate", selectors=("beta",), sink="speakers",
                                       follow=False))

        self.kill_child(child)
        self.assertEqual(server.state(), "stale")
        crashed = self.snapshot()
        self.assertEqual(crashed["streams"][20]["sink"], CAPTURE_SINK)
        self.assertIn(CAPTURE_SINK, crashed["sinks"])
        self.assertNotEqual(crashed["modules"], before["modules"])

        report = server.repair()
        after = self.snapshot()
        self.assertEqual(server.state(), "inactive")
        self.assert_restored(before, after)
        self.assertEqual(report.streams_restored, 1)
        self.assertGreaterEqual(report.modules_unloaded, 1)

        second = server.repair()
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(second.streams_restored, 0)
        self.assertEqual(second.modules_unloaded, 0)
        self.assertFalse(second.default_sink_restored)

    def test_module_ownership_requires_matching_name_and_arguments(self) -> None:
        before = self.snapshot()

        # Discover exactly which modules afd loads by opening and closing once.
        probe = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", listen=True,
            follow=False))
        during = self.snapshot()
        probe.close()
        added = [entry for entry in during["modules"] if entry not in before["modules"]]
        foreign_arguments = [argument for name, argument in added
                             if name != "module-null-sink"]
        self.assertTrue(foreign_arguments,
                        "afd did not load a listening module; added: %r" % (added,))

        # Same module name, different arguments.  Different module name, exactly afd's
        # arguments.  Neither belongs to afd and neither may be unloaded.
        def add_foreign(state):
            ms.add_module(state, ms.make_module(
                950, "module-null-sink",
                "sink_name=user_private rate=44100 channels=2 "
                "channel_map=front-left,front-right"))
            for offset, argument in enumerate(foreign_arguments, start=1):
                ms.add_module(state, ms.make_module(
                    950 + offset, "module-remap-source", argument))

        self.update_state(add_foreign)
        baseline = self.snapshot()

        child = self.spawn_child(mode="isolate", selectors=["alpha"], sink="speakers",
                                 listen=True, follow=False)
        self.wait_child_ready(child)
        self.kill_child(child)
        self.assertEqual(server.state(), "stale")

        server.repair()
        after = self.snapshot()
        self.assert_restored(baseline, after)
        self.assertIn(("module-null-sink",
                       "sink_name=user_private rate=44100 channels=2 "
                       "channel_map=front-left,front-right"), after["modules"])
        for argument in foreign_arguments:
            self.assertIn(("module-remap-source", argument), after["modules"])
        self.assertNotIn(CAPTURE_SINK, after["sinks"])

    def test_stale_owner_pid_with_wrong_start_time_is_not_active(self) -> None:
        child = self.spawn_child(mode="isolate", selectors=["alpha"], sink="speakers",
                                 listen=True, follow=False)
        self.wait_child_ready(child)
        child_pid = child.pid
        self.kill_child(child)
        self.assertEqual(server.state(), "stale")

        if not self.rewrite_journal_owner_pid(child_pid):
            self.skipTest("journal does not expose a numeric owner pid")
        # The pid is now alive (this process), but the recorded start time is the dead
        # child's: state() must not mistake it for the owner.
        self.assertEqual(server.state(), "stale")
        server.repair()
        self.assertEqual(server.state(), "inactive")
        self.assertNotIn(CAPTURE_SINK, self.snapshot()["sinks"])


if __name__ == "__main__":
    unittest.main()
