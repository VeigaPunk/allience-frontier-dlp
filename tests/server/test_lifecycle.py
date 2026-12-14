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
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SERVER_TESTS = Path(__file__).resolve().parent
MOCK_DIR = SERVER_TESTS / "mock"
if str(MOCK_DIR) not in sys.path:
    sys.path.insert(0, str(MOCK_DIR))

import mock_state as ms  # noqa: E402

import afd.formats as formats  # noqa: E402
import afd.server as server  # noqa: E402
import afd.server.core as server_core  # noqa: E402
from afd.contracts import Busy, TapRequest  # noqa: E402

PACTL = MOCK_DIR / "pactl"
CHILD = MOCK_DIR / "lifecycle_child.py"
CAPTURE_SINK = "afd_sink_lifecycle"
STEREO = ("front-left", "front-right")
SURROUND_5_1 = STEREO + ("front-center", "lfe", "rear-left", "rear-right")
SURROUND_7_1 = SURROUND_5_1 + ("side-left", "side-right")
UPMIX_PSD = {"channelmix.upmix-method": "psd"}
# How long to wait for something that has to happen. It never decides an outcome: a passing
# test does not get near it on any machine, only a broken one waits this long before failing.
PATIENCE_S = 180.0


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
            "AFD_PW_DUMP": str(MOCK_DIR / "pw-dump"),
            "AFD_PW_CLI": str(MOCK_DIR / "pw-cli"),
            "AFD_PW_METADATA": str(MOCK_DIR / "pw-metadata"),
            "AFD_MOCK_STATE": str(self.state_path),
            "AFD_MOCK_SUBSCRIBE_MARKER": str(self.tmp / "subscriptions"),
            "AFD_RUNTIME_DIR": str(self.runtime),
            "AFD_SINK_NAME": CAPTURE_SINK,
        }
        patcher = mock.patch.dict(os.environ, self.environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_base_state()
        self.addCleanup(self._kill_leftover_children)
        self._children = []
        self._subscribed_before: Dict[int, int] = {}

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
            stderr=subprocess.PIPE, text=True, timeout=PATIENCE_S)
        self.assertEqual(completed.returncode, 0,
                         "pactl %r failed: %s" % (args, completed.stderr))
        return completed

    def update_state(self, mutator) -> None:
        # Under the mock's lock: an open tap runs pactl from its own thread.
        with ms.state_transaction(self.state_path) as state:
            mutator(state)

    def add_stream(self, index: int, sink: Optional[str], **fields: Any) -> None:
        self.update_state(lambda state: ms.add_stream(
            state, ms.make_stream(index, sink, **fields)))

    def wait_until(self, description: str, predicate) -> None:
        deadline = time.monotonic() + PATIENCE_S
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("timed out waiting for " + description)
            time.sleep(0.02)

    def subscribers(self) -> List[int]:
        """Pids of the event subscriptions started so far, oldest first."""
        try:
            text = (self.tmp / "subscriptions").read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        return [int(line) for line in text.split()]

    def wait_subscribed(self, earlier: int) -> int:
        """Wait until a subscription newer than the first `earlier` ones is listening.

        From then on every change a test makes reaches the tap as an event; before, a change
        could fall between the tap's first look at the server and its subscription.
        """
        def listening() -> bool:
            pids = self.subscribers()
            return len(pids) > earlier and os.path.exists("/proc/%d" % pids[-1])

        self.wait_until("the tap's event subscription", listening)
        return self.subscribers()[-1]

    def listings(self) -> int:
        """How often the playback streams have been listed so far."""
        return int(ms.read_state(self.state_path).get("sink_input_listings", 0))

    def wait_for_stream(self, tap, index: int) -> None:
        self.wait_until("the tap to report stream %d" % index,
                        lambda: index in [stream.index for stream in tap.streams()])

    def warnings_about(self, tap, index: int):
        return [message for message in tap.warnings if "stream %d " % index in message]

    def journaled_origin(self, index: int) -> Any:
        journal = json.loads((self.runtime / "tap.json").read_text(encoding="utf-8"))
        return journal["streams"].get(str(index))

    def open_tap(self, request: TapRequest):
        earlier = len(self.subscribers())
        tap = server.open_tap(request)
        self.addCleanup(safe_close, tap)
        self.wait_subscribed(earlier)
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
        self._subscribed_before[process.pid] = len(self.subscribers())
        return process

    def wait_child_ready(self, process: subprocess.Popen) -> Dict[str, Any]:
        """The child's tap is open and its event subscription is listening."""
        ready, _, _ = select.select([process.stdout], [], [], PATIENCE_S)
        if not ready:
            process.kill()
            _, stderr = process.communicate(timeout=PATIENCE_S)
            self.fail("child tap did not become ready; stderr:\n%s" % stderr)
        line = process.stdout.readline()
        if not line:
            process.kill()
            _, stderr = process.communicate(timeout=PATIENCE_S)
            self.fail("child exited before opening the tap; stderr:\n%s" % stderr)
        try:
            payload = json.loads(line)
        except ValueError:
            self.fail("child printed unexpected readiness line: %r" % line)
        self.wait_subscribed(self._subscribed_before[process.pid])
        return payload

    def kill_child(self, process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=PATIENCE_S)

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

        report = tap.close()
        after = self.snapshot()
        # The stream now sounds somewhere it never played: the report has to say so.
        self.assertEqual(len(report.warnings), 1, report.warnings)
        self.assertIn("stream 20 ", report.warnings[0])
        self.assertIn("speakers", report.warnings[0])
        self.assertIn("headphones", report.warnings[0])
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

    # --- streams the server has not linked yet ---------------------------------------------
    #
    # A stream is listed a moment before it is connected to a sink. "headphones" is not the
    # default sink, so a stream that is restored to "the default" is visibly misplaced.
    # The mock links a stream after a set number of listings, not after a delay, so the tap
    # meets it unlinked exactly as often on a slow machine as on a fast one.

    def assert_captured_from_and_returned_to(self, tap, index: int, sink: str) -> None:
        self.assertEqual(self.journaled_origin(index), {"origin": sink})
        self.assertEqual(self.snapshot()["streams"][index]["sink"], CAPTURE_SINK)
        self.assertEqual(self.warnings_about(tap, index), [])
        report = tap.close()
        self.assertEqual(report.warnings, ())
        self.assertEqual(self.snapshot()["streams"][index]["sink"], sink)

    def test_stream_matched_before_it_is_linked_returns_to_its_own_sink(self) -> None:
        # Unlinked for this test's own listing and for the one the tap matches it in.
        self.add_stream(30, None, app_name="Late Player", links_to="headphones",
                        links_after_listings=2)
        self.assertEqual([stream.sink_name for stream in server.list_streams()
                          if stream.index == 30], [""])
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("late",), sink="speakers", follow=False))
        self.assert_captured_from_and_returned_to(tap, 30, "headphones")

    def test_stream_that_starts_while_the_tap_waits_returns_to_its_own_sink(self) -> None:
        opened: Dict[str, Any] = {}

        def open_tap() -> None:
            opened["tap"] = self.open_tap(TapRequest(
                mode="isolate", selectors=("late",), sink="speakers", wait_s=PATIENCE_S,
                follow=False))

        earlier = len(self.subscribers())
        thread = threading.Thread(target=open_tap)
        thread.start()
        # The tap found nothing and subscribed: it is waiting for its first stream.
        self.wait_subscribed(earlier)
        self.add_stream(30, None, app_name="Late Player", links_to="headphones",
                        links_after_listings=1)
        thread.join(PATIENCE_S)
        self.assertIn("tap", opened)
        self.assert_captured_from_and_returned_to(opened["tap"], 30, "headphones")

    def test_followed_stream_is_taken_only_once_it_is_linked(self) -> None:
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha", "late"), sink="speakers", follow=True))
        self.add_stream(30, None, app_name="Late Player", links_to="headphones",
                        links_after_listings=1)
        self.wait_for_stream(tap, 30)
        self.assert_captured_from_and_returned_to(tap, 30, "headphones")

    def test_system_tap_sorts_out_streams_that_are_not_linked_yet(self) -> None:
        # One asked for a sink of its own; the other for none and so follows the default,
        # which the tap is about to take over. Both are still unlinked when the tap, having
        # taken the default, lists the streams to move.
        self.add_stream(30, None, app_name="Pinned", links_to="headphones",
                        links_after_listings=1)
        self.add_stream(31, None, app_name="Floating", links_after_listings=1)
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.assertIsNone(self.journaled_origin(31))
        self.wait_for_stream(tap, 31)
        self.assertEqual(self.snapshot()["streams"][31]["sink"], CAPTURE_SINK)
        self.assert_captured_from_and_returned_to(tap, 30, "headphones")
        self.assertEqual(self.snapshot()["streams"][31]["sink"], "speakers")

    def test_stream_that_is_never_linked_is_restored_by_what_it_asked_for(self) -> None:
        self.add_stream(30, None, app_name="Pinned", links_to="headphones")
        self.add_stream(31, None, app_name="Floating")
        # No waiting at all: these streams never link, so there is nothing to outrun.
        with mock.patch.object(server_core, "_LINK_TIMEOUT_S", 0.0):
            tap = self.open_tap(TapRequest(
                mode="isolate", selectors=("pinned", "floating"), sink="speakers",
                follow=False))
        self.assertEqual(self.journaled_origin(30), {"origin": "headphones", "guessed": True})
        self.assertEqual(self.journaled_origin(31), {"origin": "", "guessed": True})
        self.assertIn("headphones", self.warnings_about(tap, 30)[0])
        self.assertIn("default output", self.warnings_about(tap, 31)[0])

        report = tap.close()
        placed = self.snapshot()["streams"]
        self.assertEqual((placed[30]["sink"], placed[31]["sink"]), ("headphones", "speakers"))
        # Neither went back to a sink it had played on: both are reported.
        self.assertEqual(len(report.warnings), 2, report.warnings)
        self.assertIn("stream 30 ", report.warnings[0])
        self.assertIn("headphones", report.warnings[0])
        self.assertIn("stream 31 ", report.warnings[1])
        self.assertIn("default output", report.warnings[1])
        self.assertEqual(server.state(), "inactive")

    def test_followed_stream_that_is_never_linked_is_taken_with_a_guessed_origin(self) -> None:
        with mock.patch.object(server_core, "_LINK_TIMEOUT_S", 0.0):
            tap = self.open_tap(TapRequest(
                mode="isolate", selectors=("alpha", "pinned"), sink="speakers", follow=True))
            self.add_stream(30, None, app_name="Pinned", links_to="headphones")
            self.wait_for_stream(tap, 30)
        self.assertEqual(self.journaled_origin(30), {"origin": "headphones", "guessed": True})
        self.assertEqual(len(self.warnings_about(tap, 30)), 1, tap.warnings)
        report = tap.close()
        self.assertEqual(self.snapshot()["streams"][30]["sink"], "headphones")
        self.assertEqual(len(report.warnings), 1, report.warnings)

    def test_stream_returns_to_a_sink_whose_name_is_a_number(self) -> None:
        # pactl reads "11" as the sink with index 11, which here is "headphones".
        def numeric_name(state):
            ms.add_sink(state, ms.make_sink(12, "11"))
            ms.add_stream(state, ms.make_stream(30, "11", app_name="Numbered"))

        self.update_state(numeric_name)
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("numbered",), sink="speakers", follow=False))
        self.assertEqual(self.snapshot()["streams"][30]["sink"], CAPTURE_SINK)
        tap.close()
        self.assertEqual(self.snapshot()["streams"][30]["sink"], "11")

    def test_repair_returns_a_followed_late_stream_to_its_own_sink(self) -> None:
        child = self.spawn_child(mode="isolate", selectors=["alpha", "late"],
                                 sink="speakers", listen=True, follow=True)
        self.wait_child_ready(child)
        self.add_stream(30, None, app_name="Late Player", links_to="headphones",
                        links_after_listings=1)
        self.wait_until("the child to follow the late stream",
                        lambda: self.snapshot()["streams"][30]["sink"] == CAPTURE_SINK)
        self.kill_child(child)
        report = server.repair()
        self.assertEqual(report.warnings, ())
        self.assertEqual(self.snapshot()["streams"][30]["sink"], "headphones")

    # --- capture-sink shape ---------------------------------------------------------------

    def test_unknown_program_gets_a_7_1_sink_and_streams_keep_their_own_shape(self) -> None:
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        capture = self.snapshot()["sinks"][CAPTURE_SINK]
        self.assertEqual(capture["channel_map"], SURROUND_7_1)
        self.assertEqual(tap.channels, formats.LAYOUTS["7.1"])
        self.assertEqual((tap.spec.rate, tap.spec.channels), (48000, 8))
        # The caller narrows the recording to what really played: the streams stay stereo.
        self.assertEqual([(stream.index, stream.channels) for stream in tap.streams()],
                         [(20, ("FL", "FR")), (21, ("FL", "FR"))])
        self.assertEqual(tap.warnings, ())
        tap.close()

        tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        self.assertEqual(self.snapshot()["sinks"][CAPTURE_SINK]["channel_map"], SURROUND_7_1)
        self.assertEqual(tap.channels, formats.LAYOUTS["7.1"])
        self.assertEqual(tap.streams(), ())
        self.assertEqual(tap.warnings, ())

    def test_explicit_layout_wins_in_every_mode(self) -> None:
        for request, layout in (
            (TapRequest(mode="system", sink="speakers", layout="5.1"), "5.1"),
            (TapRequest(mode="exec", sink="speakers", layout="quad"), "quad"),
            (TapRequest(mode="isolate", selectors=("alpha",), sink="speakers",
                        layout="5.1(side)", follow=False), "5.1(side)"),
        ):
            with self.subTest(mode=request.mode):
                tap = self.open_tap(request)
                self.assertEqual(tap.channels, formats.LAYOUTS[layout])
                self.assertEqual(self.snapshot()["sinks"][CAPTURE_SINK]["channel_map"],
                                 formats.ff_to_pulse_map(formats.LAYOUTS[layout]))
                tap.close()

    def test_pulseaudio_keeps_narrow_sinks_and_says_surround_needs_a_layout(self) -> None:
        def native_pulseaudio(state):
            state["server"]["name"] = "pulseaudio"
            state["server"]["default_sink"] = "wide"
            ms.add_sink(state, ms.make_sink(12, "wide", format="s24le", rate=44100,
                                            channel_map=SURROUND_5_1))

        self.update_state(native_pulseaudio)
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.assertEqual(tap.channels, formats.LAYOUTS["5.1"])
        self.assertEqual((tap.spec.format, tap.spec.rate), ("s24le", 44100))
        self.assertTrue([message for message in tap.warnings
                         if "PulseAudio" in message and "--layout" in message],
                        tap.warnings)
        # PulseAudio widens the stereo streams to 5.1 by itself: each one is named.
        self.assertTrue(self.warnings_about(tap, 20), tap.warnings)
        tap.close()

        tap = self.open_tap(TapRequest(mode="exec", sink="speakers"))
        self.assertEqual(tap.channels, ("FL", "FR"))
        self.assertTrue([message for message in tap.warnings
                         if "PulseAudio" in message and "--layout" in message],
                        tap.warnings)

    # --- captured streams ------------------------------------------------------------------

    def test_streams_reports_a_stream_that_ended_before_close(self) -> None:
        tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        self.add_stream(30, CAPTURE_SINK, channel_map=SURROUND_5_1, app_name="Gamma")
        self.wait_for_stream(tap, 30)
        self.update_state(lambda state: state["sink_inputs"].remove(ms.find_stream(state, 30)))
        tap.close()
        self.assertEqual([(stream.index, stream.channels) for stream in tap.streams()],
                         [(30, formats.LAYOUTS["5.1"])])

    def test_close_reports_a_stream_whose_event_never_arrived(self) -> None:
        listed = self.listings()
        with mock.patch.dict(os.environ, {"AFD_MOCK_SUBSCRIBE_SILENT": "1"}):
            tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        # The watcher looks twice when it starts; with no event it never looks again.
        self.wait_until("the watcher's two opening scans",
                        lambda: self.listings() >= listed + 2)
        self.add_stream(31, CAPTURE_SINK, channel_map=STEREO, app_name="Delta")
        self.assertEqual(self.listings(), listed + 2)
        self.assertEqual(tap.streams(), ())
        tap.close()
        self.assertEqual([(stream.index, stream.channels) for stream in tap.streams()],
                         [(31, ("FL", "FR"))])
        self.assertEqual(self.snapshot()["streams"][31]["sink"], "speakers")

    def test_close_restores_even_when_the_last_stream_listing_fails(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        with mock.patch.object(type(tap), "_admit", side_effect=RuntimeError("listing broke")):
            tap.close()
        self.assert_restored(before, self.snapshot())
        self.assertEqual(server.state(), "inactive")

    def test_close_returns_when_pactl_is_a_wrapper_that_leaves_a_child_behind(self) -> None:
        wrapper = self.tmp / "pactl-wrapper"
        wrapper.write_text('#!/bin/sh\n"%s" "$@"\n' % PACTL, encoding="utf-8")
        wrapper.chmod(0o755)
        with mock.patch.dict(os.environ, {"AFD_PACTL": str(wrapper)}):
            tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
            subscriber = self.subscribers()[-1]
            # A close() that hangs must fail this test, not stall the whole run.
            closing = threading.Thread(target=tap.close, daemon=True)
            closing.start()
            closing.join(PATIENCE_S)
            self.assertFalse(closing.is_alive(), "close() did not return")
        self.assertNotIn(CAPTURE_SINK, self.snapshot()["sinks"])
        # The real subscriber behind the wrapper is gone too, not left holding the pipe.
        self.wait_until("the subscriber to exit",
                        lambda: not os.path.exists("/proc/%d" % subscriber))

    def test_stream_that_ends_while_the_tap_opens_does_not_abort_the_capture(self) -> None:
        with mock.patch.dict(os.environ, {"AFD_MOCK_ENDS_BEFORE_MOVE": "20"}):
            tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.assertEqual([stream.index for stream in tap.streams()], [21])
        self.assertEqual(self.snapshot()["streams"][21]["sink"], CAPTURE_SINK)
        tap.close()
        after = self.snapshot()
        self.assertEqual(after["streams"][21]["sink"], "headphones")
        self.assertEqual(after["default_sink"], "speakers")
        self.assertNotIn(CAPTURE_SINK, after["sinks"])

    def test_a_move_the_server_silently_undid_is_made_again(self) -> None:
        before = self.snapshot()
        with mock.patch.dict(os.environ, {"AFD_MOCK_LOSES_FIRST_MOVE": "20"}):
            tap = self.open_tap(TapRequest(
                mode="isolate", selectors=("alpha",), sink="speakers", follow=False))
        self.assertEqual(self.snapshot()["streams"][20]["sink"], CAPTURE_SINK)
        self.assertEqual(tap.warnings, ())
        tap.close()
        self.assert_restored(before, self.snapshot())

    def test_monitor_reports_the_streams_of_the_monitored_sink_only(self) -> None:
        before = self.snapshot()
        tap = self.open_tap(TapRequest(mode="monitor", sink="headphones"))
        self.wait_for_stream(tap, 21)
        self.add_stream(32, "headphones", app_name="Epsilon")
        self.wait_for_stream(tap, 32)
        self.assertEqual([stream.index for stream in tap.streams()], [21, 32])
        self.update_state(lambda state: state["sink_inputs"].remove(ms.find_stream(state, 32)))
        tap.close()
        self.assertEqual([stream.index for stream in tap.streams()], [21, 32])
        self.assert_restored(before, self.snapshot())

    def test_a_stream_with_channels_the_sink_lacks_is_named_with_the_remedy(self) -> None:
        tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        self.add_stream(30, CAPTURE_SINK, app_name="Wide", channel_map=SURROUND_5_1 + (
            "front-left-of-center", "front-right-of-center"))
        self.add_stream(31, CAPTURE_SINK, app_name="Solo", channel_map=("mono",))
        self.add_stream(32, CAPTURE_SINK, app_name="Fits", channel_map=SURROUND_5_1)
        for index in (30, 31, 32):
            self.wait_for_stream(tap, index)
        wide = self.warnings_about(tap, 30)
        self.assertEqual(len(wide), 1, tap.warnings)
        self.assertIn("(Wide)", wide[0])
        self.assertIn("FLC, FRC", wide[0])
        self.assertIn("--layout '7.1(wide)'", wide[0])
        mono = self.warnings_about(tap, 31)
        self.assertEqual(len(mono), 1, tap.warnings)
        self.assertIn("--layout mono", mono[0])
        self.assertEqual(self.warnings_about(tap, 32), [])
        tap.close()

        # The same rule guards an explicit layout that is narrower than the program.
        tap = self.open_tap(TapRequest(mode="exec", sink="speakers", layout="stereo",
                                       listen=False))
        self.add_stream(33, CAPTURE_SINK, app_name="Film", channel_map=SURROUND_5_1)
        self.wait_for_stream(tap, 33)
        film = self.warnings_about(tap, 33)
        self.assertEqual(len(film), 1, tap.warnings)
        self.assertIn("FC, LFE, BL, BR", film[0])
        self.assertIn("--layout 5.1", film[0])

    # --- upmix ------------------------------------------------------------------------------

    def make_alpha_upmix(self) -> None:
        def configure(state):
            stream = ms.find_stream(state, 20)
            stream["channelmix"].update(UPMIX_PSD)
            stream["properties"].update(UPMIX_PSD)

        self.update_state(configure)

    def test_upmixing_stream_is_switched_off_before_the_move_and_back_on_close(self) -> None:
        self.make_alpha_upmix()
        before = self.snapshot()
        journal_at_switch = self.tmp / "journal-at-switch.json"
        with mock.patch.dict(os.environ,
                             {"AFD_MOCK_JOURNAL_AT_SWITCH": str(journal_at_switch)}):
            tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        during = self.snapshot()["streams"]
        self.assertEqual(during[20]["sink"], CAPTURE_SINK)
        self.assertIs(during[20]["upmix"], False)
        # Off while it still played on its own sink: not one widened sample is captured.
        self.assertEqual(ms.find_stream(ms.read_state(self.state_path), 20)["switched_on"],
                         ["speakers"])
        # A crash right at the switch would have left a journal that names the stream.
        self.assertIn("20", json.loads(journal_at_switch.read_text(encoding="utf-8"))["upmix"])
        # A stream that synthesizes nothing is left exactly as it was.
        self.assertIs(during[21]["upmix"], True)
        # Switched off before its first sample reached the capture sink: nothing to report.
        self.assertEqual(tap.warnings, ())
        report = tap.close()
        self.assertEqual(report.warnings, ())
        self.assert_restored(before, self.snapshot())

    def test_stream_born_upmixing_on_the_capture_sink_is_switched_off_and_reported(self) -> None:
        tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        self.add_stream(30, CAPTURE_SINK, app_name="Late", channelmix=UPMIX_PSD)
        self.wait_for_stream(tap, 30)
        self.wait_until("the upmix warning", lambda: self.warnings_about(tap, 30))
        self.assertIs(self.snapshot()["streams"][30]["upmix"], False)
        self.assertIn("first moments", self.warnings_about(tap, 30)[0])
        tap.close()
        after = self.snapshot()["streams"][30]
        self.assertEqual((after["sink"], after["upmix"]), ("speakers", True))

    def test_upmix_of_a_stream_that_ended_does_not_keep_the_journal(self) -> None:
        self.make_alpha_upmix()
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.update_state(lambda state: state["sink_inputs"].remove(ms.find_stream(state, 20)))
        report = tap.close()
        self.assertEqual(report.warnings, ())
        self.assertEqual(server.state(), "inactive")

    def test_next_tap_inherits_an_upmix_the_repair_could_not_switch_back(self) -> None:
        self.make_alpha_upmix()
        before = self.snapshot()
        child = self.spawn_child(mode="system", sink="speakers", listen=True)
        self.wait_child_ready(child)
        self.kill_child(child)
        # The node does not answer while the next capture starts.
        with mock.patch.dict(os.environ, {"AFD_MOCK_PW_CLI_INERT": "1"}):
            tap = self.open_tap(TapRequest(mode="exec", sink="speakers", listen=False))
        self.assertIs(self.snapshot()["streams"][20]["upmix"], False)
        self.assertTrue([message for message in tap.warnings if "stream 20" in message],
                        tap.warnings)
        tap.close()
        self.assert_restored(before, self.snapshot())
        self.assertEqual(server.state(), "inactive")

    def test_stream_shaped_like_the_sink_is_never_touched(self) -> None:
        self.make_alpha_upmix()
        tap = self.open_tap(TapRequest(
            mode="isolate", selectors=("alpha",), sink="speakers", follow=False))
        self.assertIs(self.snapshot()["streams"][20]["upmix"], True)
        self.assertEqual(tap.warnings, ())

    def test_upmix_that_cannot_be_switched_off_is_a_warning(self) -> None:
        self.make_alpha_upmix()
        with mock.patch.dict(os.environ, {"AFD_MOCK_PW_CLI_INERT": "1"}):
            tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        stuck = self.warnings_about(tap, 20)
        self.assertEqual(len(stuck), 1, tap.warnings)
        self.assertIn("could not switch that off", stuck[0])
        self.assertIn("--layout stereo", stuck[0])
        tap.close()

        # Without PipeWire's own tools the stream's property list still tells, and only the
        # stream that really upmixes is named.
        before = self.snapshot()
        with mock.patch.dict(os.environ, {"AFD_PW_DUMP": str(self.tmp / "no-such-pw-dump")}):
            tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
            self.assertEqual(len(tap.warnings), 1, tap.warnings)
            self.assertIn("stream 20 ", tap.warnings[0])
            self.assertIn("pw-dump", tap.warnings[0])
            self.assertIn("--layout stereo", tap.warnings[0])
            report = tap.close()
        self.assertEqual(report.warnings, ())
        self.assert_restored(before, self.snapshot())
        self.assertEqual(server.state(), "inactive")

    def test_repair_switches_upmix_back_on_after_sigkill(self) -> None:
        self.make_alpha_upmix()
        before = self.snapshot()
        child = self.spawn_child(mode="system", sink="speakers", listen=True)
        self.wait_child_ready(child)
        self.kill_child(child)
        crashed = self.snapshot()["streams"][20]
        self.assertEqual((crashed["sink"], crashed["upmix"]), (CAPTURE_SINK, False))

        report = server.repair()
        self.assertEqual(report.warnings, ())
        self.assert_restored(before, self.snapshot())
        self.assertEqual(server.state(), "inactive")

    # --- rate -------------------------------------------------------------------------------

    def test_capture_follows_the_rate_the_graph_carries_the_program_at(self) -> None:
        def off_rate(state):
            ms.find_stream(state, 20)["sample_spec"]["rate"] = 44100

        self.update_state(off_rate)
        request = TapRequest(mode="isolate", selectors=("alpha",), sink="speakers",
                             follow=False)
        # A graph fixed at 48 kHz resamples the stream before any sink: capturing at 44.1 kHz
        # would resample a second time.
        tap = self.open_tap(request)
        self.assertEqual(tap.spec.rate, 48000)
        rate = self.warnings_about(tap, 20)
        self.assertEqual(len(rate), 1, tap.warnings)
        self.assertIn("44100 Hz", rate[0])
        self.assertIn("48000 Hz", rate[0])
        tap.close()

        self.update_state(
            lambda state: state["server"]["clock"].update(allowed=[44100, 48000]))
        tap = self.open_tap(request)
        self.assertEqual(tap.spec.rate, 44100)
        self.assertEqual(tap.warnings, ())
        tap.close()

        # A sink that has to serve programs of any rate runs at the default sink's; the
        # graph could carry this one, so the remedy is the capture rate.
        tap = self.open_tap(TapRequest(mode="system", sink="speakers"))
        self.assertEqual(tap.spec.rate, 48000)
        self.assertIn("--rate 44100", self.warnings_about(tap, 20)[0])
        tap.close()

        def native_pulseaudio(state):
            state["server"]["name"] = "pulseaudio"
            del state["server"]["clock"]

        self.update_state(native_pulseaudio)
        tap = self.open_tap(request)
        self.assertEqual(tap.spec.rate, 44100)
        self.assertEqual(tap.warnings, ())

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
        subscriber = self.subscribers()[-1]
        with self.assertRaises(Busy):
            server.open_tap(TapRequest(mode="isolate", selectors=("beta",), sink="speakers",
                                       follow=False))

        self.kill_child(child)
        self.assertEqual(server.state(), "stale")
        # The killed owner's event subscriber must not be left running for ever.
        self.wait_until("the orphaned subscriber to exit",
                        lambda: not os.path.exists("/proc/%d" % subscriber))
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
