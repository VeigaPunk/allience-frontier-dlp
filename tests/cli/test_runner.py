"""Hermetic tests for ``afd.runner.run_capture`` and the ``afd run`` child lifecycle.

The real packages ``afd.server``, ``afd.capture`` and ``afd.post`` are absent from
this checkout, so every test injects in-memory fakes through ``sys.modules`` and
restores the import table, the package attributes, the signal handlers and the
environment before it returns.

The command lifecycle tests start real, short-lived Python processes through
``run_capture`` itself; they live only long enough to observe ``PULSE_SINK``, the
exit status reported in the summary and the kill path when the recorder fails.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from unittest import mock

import afd
from afd import runner
from afd.contracts import (
    Analysis,
    Busy,
    CaptureFailed,
    CaptureRequest,
    CaptureResult,
    ChannelStats,
    Loudness,
    Output,
    PostOptions,
    Progress,
    RestoreReport,
    SampleSpec,
    Stream,
    TapRequest,
    UsageError,
)

from ..scratch import scratch_root

BASE = scratch_root("runner-tests")
MODULE_NAMES = ("afd.server", "afd.capture", "afd.post")
PACKAGE_NAMES = ("server", "capture", "post")
SIGNALS = tuple(
    value
    for value in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
    if value is not None
)
_MISSING = object()
STARTED_AT = 1700000000.0


def _analysis(
    layout: str = "stereo",
    rate: int = 48000,
    duration_s: float = 1.0,
) -> Analysis:
    return Analysis(
        duration_s=duration_s,
        rate=rate,
        layout=layout,
        effective_layout=layout,
        channels=(
            ChannelStats("FL", -3.0, -18.0, True, 0.5),
            ChannelStats("FR", -3.0, -18.0, True, 0.5),
        ),
        loudness=Loudness(-14.0, 5.0, -1.0),
        leading_silence_s=0.0,
        trailing_silence_s=0.0,
        sections=((0.0, duration_s),),
    )


class _FakeTap:
    """Minimal implementation of ``contracts.Tap`` that records its close."""

    def __init__(
        self,
        events: List[str],
        source: str = "afd_sink.monitor",
        spec: SampleSpec = SampleSpec("s24le", 48000, 2),
        channels: Sequence[str] = ("FL", "FR"),
        sink_name: Optional[str] = "afd_sink",
        streams: Sequence[Stream] = (),
        warnings: Sequence[str] = (),
    ) -> None:
        self.events = events
        self.mode = "exec"
        self.warnings = tuple(warnings)
        self.source = source
        self.spec = spec
        self.channels = tuple(channels)
        self.sink_name = sink_name
        self._streams = tuple(streams)
        self.closed = False
        self.close_calls = 0

    def streams(self) -> Tuple[Stream, ...]:
        return self._streams

    def close(self) -> RestoreReport:
        self.close_calls += 1
        self.closed = True
        self.events.append("tap.close")
        return RestoreReport(
            streams_restored=len(self._streams),
            modules_unloaded=1,
            default_sink_restored=True,
        )


class _Fakes:
    """In-memory stand-ins for the three packages ``run_capture`` imports."""

    def __init__(self, tap: _FakeTap) -> None:
        self.events: List[str] = []
        self.tap = tap
        self.tap.events = self.events
        self.open_calls: List[TapRequest] = []
        self.record_calls: List[Tuple[CaptureRequest, threading.Event, Optional[Any]]] = []
        self.process_calls: List[Dict[str, Any]] = []
        self.record_hook: Optional[Any] = None
        self.record_error: Optional[BaseException] = None
        self.process_error: Optional[BaseException] = None
        self.result_warnings: Tuple[str, ...] = ("test recorder warning",)
        self.report_progress_first = True
        self.last_result: Optional[CaptureResult] = None

    # afd.server
    def open_tap(self, request: TapRequest) -> _FakeTap:
        self.events.append("open_tap")
        self.open_calls.append(request)
        return self.tap

    # afd.capture
    def record(
        self,
        request: CaptureRequest,
        stop: threading.Event,
        on_progress: Optional[Any] = None,
    ) -> CaptureResult:
        self.events.append("record")
        self.record_calls.append((request, stop, on_progress))
        request.master_path.write_bytes(b"fake master samples")
        if on_progress is not None and self.report_progress_first:
            on_progress(Progress(elapsed_s=0.5, heard_audio=True, silent_for_s=0.0))
        if self.record_hook is not None:
            result = self.record_hook(request, stop, on_progress)
        elif self.record_error is not None:
            raise self.record_error
        else:
            result = self.result(request)
        self.last_result = result
        return result

    def result(self, request: CaptureRequest, stop_reason: str = "stop-event") -> CaptureResult:
        return CaptureResult(
            master_path=request.master_path,
            backend="ffmpeg-pulse",
            spec=request.spec,
            channels=request.channels,
            started_at=STARTED_AT,
            duration_s=1.25,
            stop_reason=stop_reason,
            command=("ffmpeg", "-f", "pulse", "-i", request.source),
            warnings=self.result_warnings,
        )

    # afd.post
    def process(
        self,
        master: Path,
        out: Path,
        options: PostOptions,
        context: Mapping[str, Any],
    ) -> List[Output]:
        self.events.append("process")
        call = {
            "master": Path(master),
            "out": Path(out),
            "options": options,
            "context": dict(context),
            "master_existed": Path(master).exists(),
            "tap_closed": self.tap.closed,
        }
        self.process_calls.append(call)
        if self.process_error is not None:
            raise self.process_error
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"encoded audio")
        manifest = out_path.with_name(out_path.name + ".json")
        manifest.write_text("{}", encoding="utf-8")
        analysis = _analysis(layout="stereo", rate=48000, duration_s=1.0)
        return [
            Output(
                path=out_path,
                manifest_path=manifest,
                codec=options.codec,
                layout="stereo",
                rate=48000,
                bits=options.bits,
                start_s=0.0,
                end_s=1.0,
                analysis=analysis,
            )
        ]


@contextlib.contextmanager
def _fake_packages(fakes: _Fakes):
    """Inject the fake packages and put the import table back afterwards."""
    modules = {
        "server": types.ModuleType("afd.server"),
        "capture": types.ModuleType("afd.capture"),
        "post": types.ModuleType("afd.post"),
    }
    modules["server"].open_tap = fakes.open_tap
    modules["capture"].record = fakes.record
    modules["post"].process = fakes.process
    saved_modules = {name: sys.modules.get(name, _MISSING) for name in MODULE_NAMES}
    saved_attrs = {name: getattr(afd, name, _MISSING) for name in PACKAGE_NAMES}
    try:
        for name in PACKAGE_NAMES:
            sys.modules["afd." + name] = modules[name]
            setattr(afd, name, modules[name])
        yield fakes
    finally:
        for name, old in saved_modules.items():
            if old is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        for name, old in saved_attrs.items():
            if old is _MISSING:
                if hasattr(afd, name):
                    delattr(afd, name)
            else:
                setattr(afd, name, old)


class _RunnerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        BASE.mkdir(parents=True, exist_ok=True)
        self.scratch = Path(tempfile.mkdtemp(prefix="runner-", dir=str(BASE)))
        (self.scratch / "home").mkdir()
        (self.scratch / "xdg").mkdir()
        (self.scratch / "config").mkdir()
        (self.scratch / "cache").mkdir()
        self._saved_env: Dict[str, Any] = {}
        environment = {
            "HOME": str(self.scratch / "home"),
            "XDG_CONFIG_HOME": str(self.scratch / "config"),
            "XDG_RUNTIME_DIR": str(self.scratch / "xdg"),
            "XDG_CACHE_HOME": str(self.scratch / "cache"),
            "AFD_RUNTIME_DIR": str(self.scratch / "runtime"),
        }
        for key, value in environment.items():
            self._saved_env[key] = os.environ.get(key, _MISSING)
            os.environ[key] = value
        self._saved_handlers = {signum: signal.getsignal(signum) for signum in SIGNALS}
        # Tests that start a command do not wait out the silence recorded around it.
        margin = mock.patch.object(runner, "_EDGE_MARGIN_S", 0.0)
        margin.start()
        self.addCleanup(margin.stop)
        self._saved_modules = {name: sys.modules.get(name, _MISSING) for name in MODULE_NAMES}
        self._saved_attrs = {name: getattr(afd, name, _MISSING) for name in PACKAGE_NAMES}
        self._child_pids: List[int] = []

    def tearDown(self) -> None:
        for pid in self._child_pids:
            try:
                cmdline = Path("/proc/%d/cmdline" % pid).read_bytes()
            except OSError:
                continue
            if str(self.scratch).encode() not in cmdline:
                continue
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        for key, old in self._saved_env.items():
            if old is _MISSING:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(self.scratch, ignore_errors=True)

    # --- helpers -----------------------------------------------------------------

    def _make_options(self, **changes: Any) -> runner.RunOptions:
        values: Dict[str, Any] = {
            "tap": TapRequest(mode="exec", sink="speakers", layout="stereo", rate=48000),
            "backend": "auto",
            "duration_s": None,
            "stop_after_silence_s": None,
            "post": PostOptions(trim=True, codec="flac", bits=24, min_silence_s=0.0),
            "silence_threshold_db": -80.0,
            "output": str(self.scratch / "dest" / "take"),
            "keep_master": False,
        }
        values.update(changes)
        return runner.RunOptions(**values)

    def _stream(self, index: int = 1) -> Stream:
        return Stream(
            index=index,
            sink_name="speakers",
            spec=SampleSpec("s24le", 48000, 2),
            channels=("FL", "FR"),
            channel_map=("front-left", "front-right"),
            app_name="Player",
            app_binary="player",
            pid=4321,
            media_name="Track",
            corked=False,
            muted=False,
            volume_percent=100.0,
        )

    def _new_fakes(self, streams: Sequence[Stream] = ()) -> _Fakes:
        return _Fakes(_FakeTap(events=[], streams=streams))

    def _assert_clean(self) -> None:
        for name in MODULE_NAMES:
            actual = sys.modules.get(name, _MISSING)
            expected = self._saved_modules[name]
            if expected is _MISSING:
                self.assertIs(actual, _MISSING, "%s leaked into sys.modules" % name)
            else:
                self.assertIs(actual, expected, "%s was not restored" % name)
        for name in PACKAGE_NAMES:
            actual = getattr(afd, name, _MISSING)
            expected = self._saved_attrs[name]
            if expected is _MISSING:
                self.assertIs(actual, _MISSING, "afd.%s leaked onto the package" % name)
            else:
                self.assertIs(actual, expected, "afd.%s was not restored" % name)
        for signum in SIGNALS:
            self.assertEqual(
                signal.getsignal(signum),
                self._saved_handlers[signum],
                "signal %s handler was not restored" % signum,
            )

    def _assert_no_watcher(self) -> None:
        alive = [
            thread
            for thread in threading.enumerate()
            if thread.name == "afd-command" and thread.is_alive()
        ]
        self.assertEqual(alive, [], "run_capture left its command watcher thread alive")

    def _pid_gone(self, pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not Path("/proc/%d" % pid).exists():
                return True
            time.sleep(0.01)
        return not Path("/proc/%d" % pid).exists()

    def _wait_pid_file(self, path: Path, timeout: float = 10.0) -> int:
        deadline = time.monotonic() + timeout
        while True:
            try:
                text = path.read_text(encoding="utf-8").strip()
            except (FileNotFoundError, UnicodeDecodeError):
                text = ""
            if text.isdigit():
                pid = int(text)
                self._child_pids.append(pid)
                return pid
            if time.monotonic() >= deadline:
                self.fail("command did not report its pid in %s" % path)
            time.sleep(0.01)


class RunnerPipelineTests(_RunnerTestCase):
    def test_order_request_context_and_master_cleanup(self) -> None:
        stream = self._stream()
        fakes = self._new_fakes(streams=(stream,))
        progress: List[Progress] = []

        def on_progress(item: Progress) -> None:
            progress.append(item)

        options = self._make_options()
        expected_output = (self.scratch / "dest" / "take.flac").absolute()

        with _fake_packages(fakes):
            summary = runner.run_capture(options, on_progress=on_progress)

        self._assert_clean()
        # open_tap -> record -> Tap.close() -> process, in that exact order.
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        self.assertIs(fakes.open_calls[0], options.tap)
        self.assertEqual(fakes.tap.close_calls, 1)
        self.assertTrue(fakes.tap.closed)

        request, stop_event, received_progress = fakes.record_calls[0]
        self.assertIsInstance(request, CaptureRequest)
        self.assertIsInstance(stop_event, threading.Event)
        self.assertIs(received_progress, on_progress)
        self.assertEqual(request.source, fakes.tap.source)
        self.assertEqual(request.spec, fakes.tap.spec)
        self.assertEqual(request.channels, ("FL", "FR"))
        self.assertEqual(request.master_path.parent, expected_output.parent)
        self.assertTrue(request.master_path.name.startswith("afd-master-"))
        self.assertEqual(request.master_path.suffix, ".caf")
        self.assertEqual(request.backend, options.backend)
        self.assertEqual(request.duration_s, options.duration_s)
        self.assertEqual(request.stop_after_silence_s, options.stop_after_silence_s)
        self.assertEqual(request.silence_threshold_db, options.silence_threshold_db)
        self.assertEqual([item.elapsed_s for item in progress], [0.5])

        call = fakes.process_calls[0]
        self.assertEqual(call["master"], request.master_path)
        self.assertTrue(call["master_existed"], "master was removed before post-processing")
        self.assertTrue(call["tap_closed"], "post-processing started before Tap.close()")
        self.assertEqual(call["out"], expected_output)
        self.assertIs(call["options"], options.post)
        context = call["context"]
        self.assertEqual(context["source"]["mode"], "exec")
        self.assertEqual(context["source"]["sink"], "speakers")
        self.assertEqual(context["source"]["selectors"], [])
        self.assertEqual(context["source"]["layout"], "stereo")
        self.assertEqual(len(context["source"]["streams"]), 1)
        serialized_stream = context["source"]["streams"][0]
        self.assertEqual(serialized_stream["index"], 1)
        self.assertEqual(serialized_stream["sink_name"], "speakers")
        self.assertEqual(serialized_stream["app_name"], "Player")
        self.assertEqual(serialized_stream["app_binary"], "player")
        self.assertEqual(serialized_stream["media_name"], "Track")
        self.assertEqual(serialized_stream["pid"], 4321)
        self.assertEqual(serialized_stream["channels"], ("FL", "FR"))
        self.assertEqual(serialized_stream["channel_map"], ("front-left", "front-right"))
        self.assertEqual(serialized_stream["spec"], {"format": "s24le", "rate": 48000, "channels": 2})
        self.assertEqual(context["capture"]["master_path"], str(request.master_path))
        self.assertEqual(context["capture"]["layout"], "stereo")
        self.assertEqual(context["capture"]["stop_reason"], "stop-event")

        self.assertEqual(len(summary.outputs), 1)
        output = summary.outputs[0]
        self.assertIsInstance(output, Output)
        self.assertEqual(output.path, expected_output)
        self.assertTrue(output.path.exists())
        self.assertTrue(output.manifest_path and output.manifest_path.exists())
        self.assertIs(summary.capture, fakes.last_result)
        self.assertEqual(summary.capture.master_path, request.master_path)
        self.assertEqual(summary.capture.backend, "ffmpeg-pulse")
        self.assertEqual(summary.capture.warnings, fakes.result_warnings)
        self.assertEqual(summary.master_path, request.master_path)
        self.assertFalse(summary.master_kept)
        self.assertIsNone(summary.command_exit_status)
        self.assertEqual(summary.declared_layout, "stereo")
        self.assertFalse(request.master_path.exists(), "successful capture kept its master")

        data = summary.as_dict()
        json.dumps(data)
        self.assertEqual(data["master_path"], str(request.master_path))
        self.assertEqual(data["outputs"][0]["path"], str(expected_output))
        self.assertEqual(data["source"]["layout"], "stereo")
        self.assertEqual(data["capture"]["layout"], "stereo")
        self.assertFalse(data["master_kept"])
        self.assertIsNone(data["command_exit_status"])

    def test_keep_master_keeps_the_file(self) -> None:
        fakes = self._new_fakes()
        options = self._make_options(keep_master=True)

        with _fake_packages(fakes):
            summary = runner.run_capture(options)

        self._assert_clean()
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        request = fakes.record_calls[0][0]
        self.assertTrue(request.master_path.exists())
        self.assertEqual(summary.master_path, request.master_path)
        self.assertTrue(summary.master_kept)

    def test_record_failure_keeps_master_and_restores_routing(self) -> None:
        fakes = self._new_fakes()
        fakes.record_error = CaptureFailed("recorder died")
        options = self._make_options()

        with _fake_packages(fakes):
            with self.assertRaises(CaptureFailed) as raised:
                runner.run_capture(options)

        self._assert_clean()
        self.assertEqual(str(raised.exception), "recorder died")
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close"])
        self.assertEqual(fakes.tap.close_calls, 1)
        self.assertEqual(fakes.process_calls, [])
        request = fakes.record_calls[0][0]
        self.assertTrue(
            request.master_path.exists(),
            "a failed capture must retain its master for recovery",
        )
        self.assertFalse((self.scratch / "dest" / "take.flac").exists())

    def test_process_failure_keeps_master_and_restores_routing(self) -> None:
        fakes = self._new_fakes()
        fakes.process_error = RuntimeError("post exploded")
        options = self._make_options()

        with _fake_packages(fakes):
            with self.assertRaises(RuntimeError) as raised:
                runner.run_capture(options)

        self._assert_clean()
        self.assertEqual(str(raised.exception), "post exploded")
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        self.assertTrue(fakes.process_calls[0]["master_existed"])
        self.assertTrue(fakes.process_calls[0]["tap_closed"])
        request = fakes.record_calls[0][0]
        self.assertTrue(
            request.master_path.exists(),
            "a post-processing failure must retain its master for recovery",
        )


class MasterLocationTests(_RunnerTestCase):
    def test_master_is_recorded_where_the_output_goes(self) -> None:
        music = self.scratch / "music"
        music.mkdir()
        cases = (
            (str(music / "take.flac"), music),
            (str(music / "take"), music),
            (str(music), music),
            (str(self.scratch / "new" / "dir") + os.sep, self.scratch / "new" / "dir"),
            (str(self.scratch / "new2" / "take.flac"), self.scratch / "new2"),
        )
        for requested, directory in cases:
            with self.subTest(requested=requested):
                master = runner.master_path(requested, "flac")
                self.assertEqual(master.parent, directory)
                self.assertTrue(directory.is_dir())
                self.assertFalse(master.exists())

        previous = os.getcwd()
        os.chdir(str(music))
        try:
            self.assertEqual(runner.master_path(None, "flac").parent, music)
        finally:
            os.chdir(previous)
        self.assertNotEqual(runner.master_path(None, "flac"), runner.master_path(None, "flac"))

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_unwritable_output_directory_is_refused_before_the_capture(self) -> None:
        locked = self.scratch / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        fakes = self._new_fakes()
        try:
            with _fake_packages(fakes):
                with self.assertRaises(UsageError):
                    runner.run_capture(self._make_options(output=str(locked / "take.flac")))
        finally:
            locked.chmod(0o700)
        self.assertEqual(fakes.events, [])


class RunnerLockTests(_RunnerTestCase):
    def test_lock_is_held_while_routing_is_changed_and_free_for_post_processing(self) -> None:
        fakes = self._new_fakes()
        held: Dict[str, bool] = {}

        def recording(request: CaptureRequest, stop: threading.Event, on_progress: Optional[Any]) -> CaptureResult:
            held["record"] = runner.capture_running()
            return fakes.result(request)

        process = fakes.process

        def processing(master: Path, out: Path, options: PostOptions, context: Mapping[str, Any]) -> List[Output]:
            held["process"] = runner.capture_running()
            return process(master, out, options, context)

        fakes.record_hook = recording
        fakes.process = processing
        with _fake_packages(fakes):
            runner.run_capture(self._make_options())

        self.assertEqual(held, {"record": True, "process": False})
        self.assertFalse(runner.capture_running())

    def test_second_capture_is_refused_before_it_touches_the_server(self) -> None:
        fakes = self._new_fakes()
        with _fake_packages(fakes), runner.capture_lock():
            with self.assertRaises(Busy):
                runner.run_capture(self._make_options())

        self.assertEqual(fakes.events, [])
        self.assertEqual(list((self.scratch / "dest").glob("afd-master-*")), [])

    def test_lock_is_released_when_the_recorder_fails(self) -> None:
        fakes = self._new_fakes()
        fakes.record_error = CaptureFailed("recorder died")
        with _fake_packages(fakes):
            with self.assertRaises(CaptureFailed):
                runner.run_capture(self._make_options())
        self.assertFalse(runner.capture_running())


class RunnerSignalTests(_RunnerTestCase):
    def test_single_sigint_finishes_cleanly_and_posts(self) -> None:
        fakes = self._new_fakes()

        def stop_on_interrupt(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            os.kill(os.getpid(), signal.SIGINT)
            if not stop.wait(5.0):
                self.fail("the first SIGINT did not set the recorder stop event")
            return fakes.result(request, stop_reason="stop-event")

        fakes.record_hook = stop_on_interrupt
        options = self._make_options()

        with _fake_packages(fakes):
            summary = runner.run_capture(options)

        self._assert_clean()
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        self.assertEqual(len(summary.outputs), 1)
        self.assertEqual(summary.capture.stop_reason, "stop-event")
        request = fakes.record_calls[0][0]
        self.assertFalse(request.master_path.exists())
        self.assertFalse(summary.master_kept)

    def test_signal_while_still_opening_gives_up_at_once(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signum):
                fakes = self._new_fakes()
                waited: List[float] = []

                def wait_for_the_target(request: TapRequest) -> _FakeTap:
                    # Like `--wait`: the server waits for a stream that never starts.
                    fakes.events.append("open_tap")
                    started = time.monotonic()
                    try:
                        threading.Timer(0.1, os.kill, (os.getpid(), signum)).start()
                        time.sleep(10.0)
                    finally:
                        waited.append(time.monotonic() - started)
                    return fakes.tap

                fakes.open_tap = wait_for_the_target
                with _fake_packages(fakes):
                    with self.assertRaises(runner.CaptureAborted) as raised:
                        runner.run_capture(self._make_options())

                self._assert_clean()
                self.assertLess(waited[0], 5.0, "the stop waited for the target instead of ending")
                self.assertEqual(fakes.events, ["open_tap"])
                self.assertIn("nothing was recorded", str(raised.exception))
                self.assertEqual(list((self.scratch / "dest").glob("afd-master-*")), [])
                self.assertFalse(runner.capture_running())

    def test_signal_while_routing_is_restored_does_not_interrupt_the_restore(self) -> None:
        fakes = self._new_fakes()
        close = fakes.tap.close

        def interrupted_close() -> RestoreReport:
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.05)
            return close()

        fakes.tap.close = interrupted_close
        with _fake_packages(fakes):
            summary = runner.run_capture(self._make_options())

        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        self.assertEqual(len(summary.outputs), 1)

    def test_term_and_hup_finish_cleanly(self) -> None:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                fakes = self._new_fakes()

                def stop_on_signal(
                    request: CaptureRequest,
                    stop: threading.Event,
                    on_progress: Optional[Any],
                ) -> CaptureResult:
                    os.kill(os.getpid(), signum)
                    if not stop.wait(5.0):
                        self.fail("termination signal did not set the stop event")
                    return fakes.result(request, stop_reason="stop-event")

                fakes.record_hook = stop_on_signal
                output = self.scratch / "dest" / ("take-%d.flac" % signum.value)
                with _fake_packages(fakes):
                    summary = runner.run_capture(self._make_options(output=str(output)))

                self._assert_clean()
                self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
                self.assertEqual(len(summary.outputs), 1)
                self.assertFalse(fakes.record_calls[0][0].master_path.exists())

    def test_second_sigint_aborts_before_post_and_keeps_master(self) -> None:
        fakes = self._new_fakes()

        def interrupt_twice(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            os.kill(os.getpid(), signal.SIGINT)
            if not stop.wait(5.0):
                self.fail("the first SIGINT did not set the recorder stop event")
            os.kill(os.getpid(), signal.SIGINT)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                time.sleep(0.005)
            self.fail("the second SIGINT did not abort the capture")
            raise AssertionError("unreachable")

        fakes.record_hook = interrupt_twice
        options = self._make_options()

        with _fake_packages(fakes):
            with self.assertRaises(runner.CaptureAborted) as raised:
                runner.run_capture(options)

        self._assert_clean()
        message = str(raised.exception)
        self.assertIn("aborted", message)
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close"])
        self.assertEqual(fakes.tap.close_calls, 1)
        self.assertEqual(fakes.process_calls, [])
        request = fakes.record_calls[0][0]
        self.assertTrue(request.master_path.exists())
        self.assertIn(str(request.master_path), message)
        self.assertFalse((self.scratch / "dest" / "take.flac").exists())


class RunnerCommandTests(_RunnerTestCase):
    def test_command_gets_pulse_sink_exit_status_and_leaves_no_child(self) -> None:
        fakes = self._new_fakes()
        fakes.tap.sink_name = "tap-test-sink"
        env_file = self.scratch / "child-env.txt"
        pid_file = self.scratch / "child.pid"
        code = (
            "import os, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(os.environ.get('PULSE_SINK', '<missing>') + ' '"
            " + os.environ.get('PIPEWIRE_NODE', '<missing>'), encoding='utf-8')\n"
            "pathlib.Path(sys.argv[2]).write_text(str(os.getpid()), encoding='utf-8')\n"
            "sys.exit(7)\n"
        )
        command = [sys.executable, "-c", code, str(env_file), str(pid_file)]

        def wait_for_command(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            if not stop.wait(10.0):
                self.fail("the command watcher did not stop the capture after the child exited")
            return fakes.result(request, stop_reason="stop-event")

        fakes.record_hook = wait_for_command
        options = self._make_options()

        with _fake_packages(fakes):
            summary = runner.run_capture(options, command=command)

        self._assert_clean()
        self._assert_no_watcher()
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close", "process"])
        # Both ways a program can be told where to play: PulseAudio protocol and PipeWire.
        self.assertEqual(env_file.read_text(encoding="utf-8"), "tap-test-sink tap-test-sink")
        pid = self._wait_pid_file(pid_file)
        self.assertTrue(self._pid_gone(pid), "command process %d outlived the capture" % pid)
        self.assertEqual(summary.command_exit_status, 7)
        self.assertEqual(summary.capture.stop_reason, "stop-event")
        self.assertTrue(fakes.process_calls[0]["master_existed"])
        self.assertFalse(fakes.record_calls[0][0].master_path.exists())

    def _pid_reporter(self, pid_file: Path) -> List[str]:
        code = (
            "import os, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8')\n"
        )
        return [sys.executable, "-c", code, str(pid_file)]

    def test_command_starts_only_once_the_recorder_is_recording(self) -> None:
        fakes = self._new_fakes()
        fakes.report_progress_first = False
        pid_file = self.scratch / "late-child.pid"
        started_before_progress: List[bool] = []

        def record_then_report(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            # A program that plays before the recorder is attached loses its first samples.
            time.sleep(0.3)
            started_before_progress.append(pid_file.exists())
            on_progress(Progress(elapsed_s=0.3, heard_audio=False, silent_for_s=0.3))
            if not stop.wait(10.0):
                self.fail("the command never ran after the recorder reported progress")
            return fakes.result(request)

        fakes.record_hook = record_then_report
        with _fake_packages(fakes):
            summary = runner.run_capture(self._make_options(), command=self._pid_reporter(pid_file))

        self._assert_no_watcher()
        self.assertEqual(started_before_progress, [False])
        self._wait_pid_file(pid_file)
        self.assertEqual(summary.command_exit_status, 0)

    def test_command_still_runs_when_the_recorder_never_reports_progress(self) -> None:
        fakes = self._new_fakes()
        fakes.report_progress_first = False
        pid_file = self.scratch / "fallback-child.pid"

        def silent_recorder(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            if not stop.wait(10.0):
                self.fail("the command was never started")
            return fakes.result(request)

        fakes.record_hook = silent_recorder
        with _fake_packages(fakes), mock.patch.object(runner, "_RECORDER_READY_TIMEOUT_S", 0.05):
            summary = runner.run_capture(self._make_options(), command=self._pid_reporter(pid_file))

        self._wait_pid_file(pid_file)
        self.assertEqual(summary.command_exit_status, 0)

    def test_silence_longer_than_trimming_needs_is_recorded_around_the_command(self) -> None:
        fakes = self._new_fakes()
        fakes.report_progress_first = False
        pid_file = self.scratch / "edges.pid"
        times: Dict[str, float] = {}

        def recorder(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            times["recording"] = time.monotonic()
            on_progress(Progress(elapsed_s=0.0, heard_audio=False, silent_for_s=0.0))
            while not pid_file.exists():
                time.sleep(0.005)
            times["started"] = time.monotonic()
            pid = self._wait_pid_file(pid_file)
            while Path("/proc/%d" % pid).exists() and not stop.is_set():
                time.sleep(0.005)
            times["exited"] = time.monotonic()
            if not stop.wait(10.0):
                self.fail("the capture was not stopped after the command exited")
            times["stopped"] = time.monotonic()
            return fakes.result(request)

        fakes.record_hook = recorder
        # Trimming removes a silence only from 0.2 s on: a shorter lead-in or tail would be
        # kept in the file as part of the program.
        options = self._make_options(post=PostOptions(min_silence_s=0.2))
        with _fake_packages(fakes), mock.patch.object(runner, "_EDGE_MARGIN_S", 0.1):
            runner.run_capture(options, command=self._pid_reporter(pid_file))

        self.assertGreaterEqual(times["started"] - times["recording"], 0.3)
        self.assertGreaterEqual(times["stopped"] - times["exited"], 0.25)

    def test_missing_command_fails_before_the_server_is_touched(self) -> None:
        fakes = self._new_fakes()
        with _fake_packages(fakes):
            with self.assertRaises(CaptureFailed) as raised:
                runner.run_capture(self._make_options(), command=["afd-test-no-such-player", "a.flac"])

        self.assertIn("afd-test-no-such-player", str(raised.exception))
        self.assertEqual(fakes.events, [])

    def test_command_never_starts_after_the_recorder_failed(self) -> None:
        fakes = self._new_fakes()
        fakes.report_progress_first = False
        fakes.record_error = CaptureFailed("recorder could not attach")
        pid_file = self.scratch / "never-child.pid"

        with _fake_packages(fakes):
            with self.assertRaises(CaptureFailed):
                runner.run_capture(self._make_options(), command=self._pid_reporter(pid_file))

        self._assert_no_watcher()
        time.sleep(0.2)
        self.assertFalse(pid_file.exists(), "the program was started although nothing records it")
        self.assertTrue(fakes.tap.closed)

    def test_recorder_failure_terminates_the_command(self) -> None:
        fakes = self._new_fakes()
        fakes.tap.sink_name = "tap-test-sink"
        pid_file = self.scratch / "recorder-child.pid"
        script = self.scratch / "sleeper.py"
        script.write_text(
            "import os, pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        command = [sys.executable, str(script), str(pid_file)]

        def fail_after_child_started(
            request: CaptureRequest,
            stop: threading.Event,
            on_progress: Optional[Any],
        ) -> CaptureResult:
            self._wait_pid_file(pid_file)
            raise CaptureFailed("recorder failed with the command still running")

        fakes.record_hook = fail_after_child_started
        options = self._make_options()

        with _fake_packages(fakes):
            with self.assertRaises(CaptureFailed) as raised:
                runner.run_capture(options, command=command)

        self._assert_clean()
        self._assert_no_watcher()
        self.assertEqual(
            str(raised.exception),
            "recorder failed with the command still running",
        )
        self.assertEqual(fakes.events, ["open_tap", "record", "tap.close"])
        self.assertEqual(fakes.process_calls, [])
        self.assertTrue(fakes.tap.closed)
        pid = self._wait_pid_file(pid_file)
        self.assertTrue(
            self._pid_gone(pid),
            "recorder failure left command process %d running" % pid,
        )
        request = fakes.record_calls[0][0]
        self.assertTrue(request.master_path.exists())


if __name__ == "__main__":
    unittest.main()
