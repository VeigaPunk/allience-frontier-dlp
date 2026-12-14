"""Hermetic behavior tests for the afd commands driven through ``afd.cli.main``.

Every case goes through the real argument parser and the real command dispatch.
The audio packages that are not part of this checkout (``afd.server``,
``afd.capture`` and ``afd.post``) are replaced in ``sys.modules`` by fakes that
return the real contract dataclasses; ``afd.session`` is faked as well so that
no process, lock file or detached worker can be touched accidentally.

Runtime, configuration and output directories live in the test scratch directory;
the environment is replaced for each test so no host ``AFD_*`` value or user
configuration leaks in.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

import afd
from afd import cli, contracts, formats

from ..scratch import scratch_root

SCRATCH_ROOT = scratch_root("command-tests")
RATE = 48000
STEREO = ("FL", "FR")
STEREO_MAP = ("front-left", "front-right")


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _analysis(**overrides):
    values = {
        "duration_s": 2.5,
        "rate": RATE,
        "layout": "stereo",
        "effective_layout": "stereo",
        "channels": (
            contracts.ChannelStats(name="FL", peak_dbfs=-3.0, rms_dbfs=-9.0, active=True, energy_share=0.75),
            contracts.ChannelStats(name="FR", peak_dbfs=-60.0, rms_dbfs=-66.0, active=False, energy_share=0.25),
        ),
        "loudness": contracts.Loudness(integrated_lufs=-14.0, range_lu=5.0, true_peak_dbtp=-1.0),
        "leading_silence_s": 0.25,
        "trailing_silence_s": 0.5,
        "sections": ((0.25, 2.0),),
        "duplicates": (),
    }
    values.update(overrides)
    return contracts.Analysis(**values)


def _stream(**overrides):
    values = {
        "index": 7,
        "sink_name": "speakers",
        "spec": contracts.SampleSpec("s16le", RATE, 2),
        "channels": STEREO,
        "channel_map": STEREO_MAP,
        "app_name": "Player",
        "app_binary": "player",
        "pid": 4321,
        "media_name": "Track",
        "corked": False,
        "muted": False,
        "volume_percent": 100.0,
        "properties": {},
    }
    values.update(overrides)
    return contracts.Stream(**values)


def _output(path: Path, analysis=None):
    return contracts.Output(
        path=path,
        manifest_path=Path(str(path) + ".json"),
        codec="flac",
        layout="stereo",
        rate=RATE,
        bits=24,
        start_s=0.25,
        end_s=2.0,
        analysis=_analysis() if analysis is None else analysis,
    )


class _FakeTap:
    def __init__(self):
        self.mode = "monitor"
        self.source = "speakers.monitor"
        self.spec = contracts.SampleSpec("s16le", RATE, len(STEREO))
        self.channels = STEREO
        self.sink_name = None
        self.warnings = ()
        self.restore_warnings = ()
        self.close_calls = 0
        self._streams = (_stream(),)
        # What the tap learns only while it is open: complete once it is closed.
        self.late_streams = ()
        self.late_warnings = ()

    def streams(self):
        return self._streams

    def close(self):
        if not self.close_calls:
            self._streams += tuple(self.late_streams)
            self.warnings += tuple(self.late_warnings)
        self.close_calls += 1
        return contracts.RestoreReport(streams_restored=1, warnings=tuple(self.restore_warnings))


class _Fakes:
    """The absent audio packages plus a session stub, recording every call."""

    def __init__(self):
        self.tap = _FakeTap()
        self.sinks = []
        self.streams = []
        self.tap_requests = []
        self.capture_requests = []
        self.post_calls = []
        self.analyze_calls = []
        self.session_calls = []
        self.open_tap_error = None
        self.record_error = None
        self.post_error = None
        self.analyze_error = None
        self.session_error = None
        self.record_wait_for_stop = False
        self.record_warnings = ()
        self.post_warnings = ()
        self.analysis = _analysis()

        self.server = types.ModuleType("afd.server")
        self.server.list_sinks = self._list_sinks
        self.server.list_streams = self._list_streams
        self.server.open_tap = self._open_tap

        self.capture = types.ModuleType("afd.capture")
        self.capture.record = self._record

        self.post = types.ModuleType("afd.post")
        self.post.analyze = self._analyze
        self.post.process = self._process

        self.session = types.ModuleType("afd.session")
        self.session.start = self._session_start
        self.session.stop = self._session_stop
        self.session.toggle = self._session_toggle
        self.session.status = self._session_status

    # -- server ---------------------------------------------------------------

    def _list_sinks(self):
        return list(self.sinks)

    def _list_streams(self):
        return list(self.streams)

    def _open_tap(self, request):
        self.tap_requests.append(request)
        if self.open_tap_error is not None:
            raise self.open_tap_error
        return self.tap

    # -- capture --------------------------------------------------------------

    def _record(self, request, stop, on_progress=None):
        self.capture_requests.append(request)
        if self.record_error is not None:
            raise self.record_error
        if on_progress is not None:
            on_progress(contracts.Progress(elapsed_s=1.0, heard_audio=False, silent_for_s=1.0))
        if self.record_wait_for_stop:
            stop.wait(5.0)
        master = Path(request.master_path)
        master.write_bytes(b"fake master")
        return contracts.CaptureResult(
            master_path=master,
            backend="ffmpeg-pulse",
            spec=request.spec,
            channels=request.channels,
            started_at=1700000000.0,
            duration_s=3.5,
            stop_reason="stop-event",
            command=("ffmpeg", "-f", "pulse", "-i", request.source),
            warnings=tuple(self.record_warnings),
        )

    # -- post -----------------------------------------------------------------

    def _analyze(self, path, threshold_db=-80.0):
        self.analyze_calls.append((Path(path), threshold_db))
        for message in self.post_warnings:
            warnings.warn(message, RuntimeWarning)
        if self.analyze_error is not None:
            raise self.analyze_error
        return self.analysis

    def _process(self, master, out, options, context):
        self.post_calls.append((Path(master), Path(out), options, dict(context)))
        for message in self.post_warnings:
            warnings.warn(message, RuntimeWarning)
        if self.post_error is not None:
            raise self.post_error
        return [_output(Path(out), analysis=self.analysis)]

    # -- session --------------------------------------------------------------

    def _session_start(self, arguments, json_output=False):
        self.session_calls.append(("start", list(arguments), json_output))
        if self.session_error is not None:
            raise self.session_error
        return 0

    def _session_stop(self, json_output=False):
        self.session_calls.append(("stop", [], json_output))
        if self.session_error is not None:
            raise self.session_error
        return 0

    def _session_toggle(self, arguments, json_output=False):
        self.session_calls.append(("toggle", list(arguments), json_output))
        if self.session_error is not None:
            raise self.session_error
        return 0

    def _session_status(self, json_output=False):
        self.session_calls.append(("status", [], json_output))
        if self.session_error is not None:
            raise self.session_error
        return 0

    # -- installation ---------------------------------------------------------

    def install(self, stack):
        modules = {
            "afd.server": self.server,
            "afd.capture": self.capture,
            "afd.post": self.post,
            "afd.session": self.session,
        }
        stack.enter_context(mock.patch.dict(sys.modules, modules))
        for name in ("server", "capture", "post", "session"):
            stack.enter_context(mock.patch.object(afd, name, getattr(self, name), create=True))


class _CliCase(unittest.TestCase):
    def setUp(self):
        _mkdir(SCRATCH_ROOT)
        self.root = Path(tempfile.mkdtemp(prefix=self._testMethodName + "-", dir=str(SCRATCH_ROOT)))
        self.addCleanup(shutil.rmtree, str(self.root), ignore_errors=True)
        self.home = _mkdir(self.root / "home")
        self.config_home = _mkdir(self.root / "config")
        self.runtime = _mkdir(self.root / "runtime")
        self.out_dir = _mkdir(self.root / "out")

        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "AFD_RUNTIME_DIR": str(self.runtime),
            "AFD_CONFIG": str(self.config_home / "afd" / "config"),
            "AFD_SINK_NAME": "afd_sink-test",
            "TMPDIR": str(_mkdir(self.root / "tmp")),
            "LANG": "C.UTF-8",
        }
        self.stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
        self.fakes = _Fakes()
        self.fakes.install(self.stack)

    def run_cli(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = cli.main(list(argv))
        return status, stdout.getvalue(), stderr.getvalue()

    def json_cli(self, argv):
        status, stdout, stderr = self.run_cli(argv)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(stderr, "")
        lines = stdout.splitlines()
        self.assertEqual(len(lines), 1, stdout)
        return json.loads(lines[0]), stdout


class JsonOutputTests(_CliCase):
    def test_record_json_is_one_machine_document(self):
        out = self.out_dir / "capture.flac"
        payload, _ = self.json_cli(["record", "-o", str(out), "--json"])

        self.assertEqual(
            set(payload),
            {"outputs", "capture", "source", "restore", "select", "warnings", "master_path",
             "master_kept", "command_exit_status"},
        )
        self.assertEqual(
            set(payload["capture"]),
            {"master_path", "backend", "spec", "channels", "started_at", "duration_s",
             "stop_reason", "command", "warnings", "layout"},
        )
        self.assertEqual(
            set(payload["outputs"][0]),
            {"path", "manifest_path", "codec", "layout", "rate", "bits", "start_s",
             "end_s", "analysis"},
        )

        master = Path(payload["master_path"])
        self.assertEqual(master.parent, self.out_dir, "the master is recorded next to its output")
        self.assertRegex(master.name, r"^afd-master-\d{8}-\d{6}-[0-9a-f]+\.caf$")
        self.assertEqual(payload["capture"]["master_path"], str(master))
        self.assertEqual(payload["capture"]["layout"], "stereo")
        self.assertEqual(payload["capture"]["spec"], {"format": "s16le", "rate": RATE, "channels": 2})
        self.assertEqual(payload["capture"]["channels"], ["FL", "FR"])
        self.assertEqual(payload["capture"]["stop_reason"], "stop-event")
        self.assertEqual(payload["capture"]["warnings"], [])
        self.assertEqual(payload["source"]["warnings"], [])
        self.assertEqual(payload["warnings"], [])
        self.assertIsNone(payload["select"])
        self.assertEqual(payload["restore"]["streams_restored"], 1)
        self.assertIsNone(payload["command_exit_status"])
        self.assertFalse(payload["master_kept"])

        output = payload["outputs"][0]
        self.assertEqual(output["path"], str(out))
        self.assertEqual(output["manifest_path"], str(out) + ".json")
        self.assertEqual(output["codec"], "flac")
        self.assertEqual(output["layout"], "stereo")
        self.assertEqual(output["bits"], 24)
        self.assertEqual(output["analysis"]["duration_s"], 2.5)
        self.assertEqual([channel["name"] for channel in output["analysis"]["channels"]], ["FL", "FR"])
        self.assertEqual(output["analysis"]["loudness"], {
            "integrated_lufs": -14.0, "range_lu": 5.0, "true_peak_dbtp": -1.0,
        })

        source = payload["source"]
        self.assertEqual(source["mode"], "monitor")
        self.assertIsNone(source["sink"])
        self.assertEqual(source["selectors"], [])
        self.assertEqual(source["layout"], "stereo")
        self.assertEqual(source["streams"][0]["app_name"], "Player")
        self.assertEqual(source["streams"][0]["pid"], 4321)

        self.assertEqual(self.fakes.tap.close_calls, 1)
        request = self.fakes.tap_requests[0]
        self.assertEqual((request.mode, request.sink), ("monitor", None))

        capture_request = self.fakes.capture_requests[0]
        self.assertEqual(capture_request.master_path, master)
        self.assertEqual(capture_request.source, "speakers.monitor")
        self.assertEqual(capture_request.backend, "auto")

        call_master, call_out, options, context = self.fakes.post_calls[0]
        self.assertEqual(call_master, master)
        self.assertEqual(call_out, out)
        self.assertEqual(options, contracts.PostOptions())
        self.assertEqual(context["source"]["mode"], "monitor")
        self.assertEqual(context["capture"]["layout"], "stereo")

        self.assertFalse(master.exists())

    def test_run_json_reports_command_status_and_exec_source(self):
        out = self.out_dir / "run.flac"
        marker = self.root / "run-marker.json"
        script = (
            "import json, os, sys\n"
            "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
            "    json.dump({'pulse_sink': os.environ.get('PULSE_SINK'), 'args': sys.argv[2:]}, handle)\n"
        )
        command = [sys.executable, "-c", script, str(marker), "alpha", "beta"]
        self.fakes.tap.sink_name = "afd_sink-run"
        self.fakes.record_wait_for_stop = True

        payload, _ = self.json_cli(["run", "-o", str(out), "--json", "--"] + command)

        self.assertEqual(payload["command_exit_status"], 0)
        self.assertEqual(payload["source"]["mode"], "exec")
        self.assertEqual(payload["source"]["selectors"], [])
        self.assertEqual(self.fakes.tap_requests[0].mode, "exec")
        self.assertEqual(payload["capture"]["stop_reason"], "stop-event")
        self.assertTrue(marker.is_file())
        seen = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(seen["pulse_sink"], "afd_sink-run")
        self.assertEqual(seen["args"], ["alpha", "beta"])

    def test_devices_json_lists_sinks_and_streams(self):
        speakers = contracts.Sink(
            index=0,
            name="speakers",
            description="Built-in Audio",
            spec=contracts.SampleSpec("s16le", RATE, 2),
            channels=STEREO,
            channel_map=STEREO_MAP,
            monitor_source="speakers.monitor",
            state="RUNNING",
            is_default=True,
            properties={"device.api": "alsa"},
        )
        hdmi = contracts.Sink(
            index=4,
            name="hdmi",
            description="HDMI output",
            spec=contracts.SampleSpec("s24le", RATE, 6),
            channels=formats.LAYOUTS["5.1"],
            channel_map=("front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right"),
            monitor_source="hdmi.monitor",
            state="IDLE",
            is_default=False,
        )
        self.fakes.sinks = [speakers, hdmi]
        self.fakes.streams = [_stream(index=9, app_name="vlc", media_name="Movie")]

        payload, _ = self.json_cli(["devices", "--json"])

        self.assertEqual(len(payload["sinks"]), 2)
        first = payload["sinks"][0]
        self.assertEqual(
            set(first),
            {"index", "name", "description", "spec", "channels", "channel_map",
             "monitor_source", "state", "is_default", "properties"},
        )
        self.assertEqual(first["index"], 0)
        self.assertEqual(first["name"], "speakers")
        self.assertEqual(first["description"], "Built-in Audio")
        self.assertEqual(first["spec"], {"format": "s16le", "rate": RATE, "channels": 2})
        self.assertEqual(first["channels"], ["FL", "FR"])
        self.assertEqual(first["channel_map"], ["front-left", "front-right"])
        self.assertEqual(first["monitor_source"], "speakers.monitor")
        self.assertEqual(first["state"], "RUNNING")
        self.assertTrue(first["is_default"])
        self.assertEqual(first["properties"], {"device.api": "alsa"})

        second = payload["sinks"][1]
        self.assertEqual(second["channels"], list(formats.LAYOUTS["5.1"]))
        self.assertEqual(second["spec"]["channels"], 6)
        self.assertFalse(second["is_default"])

        self.assertEqual(len(payload["streams"]), 1)
        entry = payload["streams"][0]
        self.assertEqual(
            set(entry),
            {"index", "sink_name", "spec", "channels", "channel_map", "app_name",
             "app_binary", "pid", "media_name", "corked", "muted", "volume_percent",
             "properties"},
        )
        self.assertEqual(entry["index"], 9)
        self.assertEqual(entry["app_name"], "vlc")
        self.assertEqual(entry["media_name"], "Movie")
        self.assertEqual(entry["channels"], ["FL", "FR"])
        self.assertEqual(entry["volume_percent"], 100.0)
        self.assertEqual(entry["spec"], {"format": "s16le", "rate": RATE, "channels": 2})

    def test_analyze_json_serializes_analysis(self):
        source = self.out_dir / "program.flac"
        source.write_bytes(b"not really audio")
        self.fakes.analysis = _analysis(
            duration_s=4.0,
            effective_layout="FL+FR",
            sections=((0.1, 1.0), (1.5, 3.9)),
            duplicates=(("FL", "FR"),),
        )

        payload, _ = self.json_cli(["analyze", str(source), "--json", "--threshold", "-55"])

        self.assertEqual(self.fakes.analyze_calls, [(source, -55.0)])
        self.assertEqual(payload, {
            "duration_s": 4.0,
            "rate": RATE,
            "layout": "stereo",
            "effective_layout": "FL+FR",
            "channels": [
                {"name": "FL", "peak_dbfs": -3.0, "rms_dbfs": -9.0, "active": True,
                 "energy_share": 0.75},
                {"name": "FR", "peak_dbfs": -60.0, "rms_dbfs": -66.0, "active": False,
                 "energy_share": 0.25},
            ],
            "loudness": {"integrated_lufs": -14.0, "range_lu": 5.0, "true_peak_dbtp": -1.0},
            "leading_silence_s": 0.25,
            "trailing_silence_s": 0.5,
            "sections": [[0.1, 1.0], [1.5, 3.9]],
            "duplicates": [["FL", "FR"]],
        })


class RecordFlowTests(_CliCase):
    def test_record_options_reach_tap_and_recorder(self):
        out = self.out_dir / "options.flac"
        status, _, stderr = self.run_cli([
            "record", "--sink", "speakers", "--layout", "5.1", "--rate", "44100",
            "--no-listen", "--no-follow", "--backend", "parec", "--duration", "5",
            "--stop-after-silence", "1.5", "--threshold", "-50",
            "-o", str(out), "--json",
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(stderr, "")

        tap_request = self.fakes.tap_requests[0]
        self.assertEqual(tap_request.mode, "monitor")
        self.assertEqual(tap_request.sink, "speakers")
        self.assertEqual(tap_request.layout, "5.1")
        self.assertEqual(tap_request.rate, 44100)
        self.assertFalse(tap_request.listen)
        self.assertFalse(tap_request.follow)
        self.assertEqual(tap_request.wait_s, 0.0)

        capture_request = self.fakes.capture_requests[0]
        self.assertEqual(capture_request.backend, "parec")
        self.assertEqual(capture_request.duration_s, 5.0)
        self.assertEqual(capture_request.stop_after_silence_s, 1.5)
        self.assertEqual(capture_request.silence_threshold_db, -50.0)
        self.assertEqual(capture_request.spec, self.fakes.tap.spec)
        self.assertEqual(capture_request.channels, STEREO)

    def test_keep_master_leaves_the_master_file(self):
        out = self.out_dir / "kept.flac"
        payload, _ = self.json_cli(["record", "-o", str(out), "--keep-master", "--json"])

        master = Path(payload["master_path"])
        self.assertTrue(payload["master_kept"])
        self.assertTrue(master.is_file())
        self.assertEqual(master.read_bytes(), b"fake master")
        self.assertEqual(master.parent, self.out_dir)

    def test_post_failure_keeps_master_and_closes_tap(self):
        out = self.out_dir / "failed.flac"
        self.fakes.post_error = contracts.AfdError("post failed: encoder unavailable")

        status, stdout, stderr = self.run_cli(["record", "-o", str(out)])

        self.assertEqual(status, int(contracts.Exit.FAILURE))
        self.assertEqual(stdout, "")
        master = self.fakes.capture_requests[0].master_path
        self.assertEqual(stderr.splitlines()[-1], "afd: post failed: encoder unavailable")
        self.assertIn(str(master), stderr, "the user is not told where the capture was kept")
        self.assertTrue(master.is_file())
        self.assertEqual(master.read_bytes(), b"fake master")
        self.assertEqual(self.fakes.tap.close_calls, 1)
        self.assertEqual(len(self.fakes.post_calls), 1)

    def test_existing_output_is_refused_before_anything_is_captured(self):
        out = self.out_dir / "taken.flac"
        out.write_bytes(b"original")

        status, stdout, stderr = self.run_cli(["record", "-o", str(out)])

        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: refusing to overwrite existing file: %s\n" % out)
        self.assertEqual(out.read_bytes(), b"original")
        self.assertEqual(self.fakes.tap_requests, [], "routing was changed for a capture that cannot be written")
        self.assertEqual(self.fakes.capture_requests, [])
        self.assertEqual(self.fakes.post_calls, [])

    def test_output_that_appears_during_the_capture_is_kept_and_the_master_survives(self):
        out = self.out_dir / "raced.flac"
        record = self.fakes.capture.record

        def record_then_collide(request, stop, on_progress=None):
            result = record(request, stop, on_progress)
            out.write_bytes(b"written by someone else")
            return result

        self.fakes.capture.record = record_then_collide
        status, stdout, stderr = self.run_cli(["record", "-o", str(out)])

        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertEqual(out.read_bytes(), b"written by someone else")
        self.assertEqual(self.fakes.post_calls, [])
        self.assertEqual(self.fakes.tap.close_calls, 1)
        master = self.fakes.capture_requests[0].master_path
        self.assertTrue(master.is_file())
        self.assertIn(str(master), stderr)

    def test_generated_name_never_replaces_an_earlier_capture(self):
        first, _ = self.json_cli(["record", "-o", str(self.out_dir) + os.sep, "--json"])
        first_path = Path(first["outputs"][0]["path"])
        first_path.write_bytes(b"earlier capture")

        second, _ = self.json_cli(["record", "-o", str(self.out_dir) + os.sep, "--json"])
        second_path = Path(second["outputs"][0]["path"])

        self.assertEqual(first_path.parent, self.out_dir)
        self.assertEqual(second_path.parent, self.out_dir)
        self.assertNotEqual(second_path, first_path)
        self.assertEqual(second_path.name, first_path.stem + "-2" + first_path.suffix)
        self.assertEqual(first_path.read_bytes(), b"earlier capture")

    def test_run_without_command_is_a_usage_error(self):
        status, stdout, stderr = self.run_cli(["run"])

        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: run requires a command after --\n")
        self.assertEqual(self.fakes.capture_requests, [])


class TrimTests(_CliCase):
    def test_trim_processes_existing_input_next_to_it(self):
        source = self.out_dir / "song.flac"
        source.write_bytes(b"audio")

        status, stdout, stderr = self.run_cli(["trim", str(source)])

        self.assertEqual(status, 0, stderr)
        self.assertEqual(stderr, "")
        expected = source.with_name("song-trimmed.flac")
        call_master, call_out, options, context = self.fakes.post_calls[0]
        self.assertEqual(call_master, source)
        self.assertEqual(call_out, expected)
        self.assertEqual(options, contracts.PostOptions())
        self.assertEqual(context, {"source": {"path": str(source)}, "capture": {}})
        self.assertTrue(stdout.splitlines()[0].startswith("file:"))
        self.assertIn(str(expected), stdout.splitlines()[0])
        self.assertIn(str(expected) + ".json", stdout)
        self.assertRegex(stdout, r"(?m)^format: +flac, 24-bit, stereo, 48000 Hz$")
        self.assertRegex(stdout, r"(?m)^FL +-3\.0 +-9\.0 +yes +75\.0%$")

    def test_trim_missing_input_exits_not_found(self):
        missing = self.out_dir / "absent.wav"

        status, stdout, stderr = self.run_cli(["trim", str(missing)])

        self.assertEqual(status, int(contracts.Exit.NOT_FOUND))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: audio file not found: %s\n" % missing)
        self.assertEqual(self.fakes.post_calls, [])

    def test_trim_refuses_existing_output(self):
        source = self.out_dir / "input.flac"
        source.write_bytes(b"source")
        destination = self.out_dir / "output.flac"
        destination.write_bytes(b"destination")

        status, stdout, stderr = self.run_cli(["trim", str(source), "-o", str(destination)])

        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: refusing to overwrite existing file: %s\n" % destination)
        self.assertEqual(self.fakes.post_calls, [])
        self.assertEqual(destination.read_bytes(), b"destination")


class ErrorReportingTests(_CliCase):
    def test_capture_errors_map_to_contract_exit_codes(self):
        cases = {
            contracts.TargetNotFound: ("open_tap", contracts.Exit.NOT_FOUND, "no such sink"),
            contracts.MissingDependency: ("open_tap", contracts.Exit.MISSING_DEP, "pactl is not installed"),
            contracts.CaptureFailed: ("record", contracts.Exit.CAPTURE_FAILED, "recorder died"),
        }
        for error_type, (stage, code, message) in cases.items():
            with self.subTest(error=error_type.__name__):
                self.fakes.open_tap_error = error_type(message) if stage == "open_tap" else None
                self.fakes.record_error = error_type(message) if stage == "record" else None
                out = self.out_dir / (error_type.__name__ + ".flac")

                status, stdout, stderr = self.run_cli(["record", "-o", str(out)])

                self.assertEqual(status, int(code))
                self.assertEqual(stdout, "")
                self.assertEqual(stderr, "afd: %s\n" % message)
                self.fakes.open_tap_error = None
                self.fakes.record_error = None

    def test_session_errors_map_to_contract_exit_codes(self):
        cases = (
            (contracts.NotActive, contracts.Exit.NOT_ACTIVE, "no capture is running"),
            (contracts.Busy, contracts.Exit.BUSY, "another afd holds the lock"),
        )
        for error_type, code, message in cases:
            with self.subTest(error=error_type.__name__):
                self.fakes.session_error = error_type(message)

                status, stdout, stderr = self.run_cli(["stop"])

                self.assertEqual(status, int(code))
                self.assertEqual(stdout, "")
                self.assertEqual(stderr, "afd: %s\n" % message)
                self.fakes.session_error = None

    def test_usage_error_maps_to_exit_two(self):
        status, stdout, stderr = self.run_cli(
            ["record", "--rate", "0", "-o", str(self.out_dir / "bad.flac")]
        )

        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: --rate must be positive\n")
        self.assertEqual(self.fakes.tap_requests, [])

    def test_unexpected_error_is_quiet_without_verbose(self):
        source = self.out_dir / "broken.flac"
        source.write_bytes(b"audio")
        self.fakes.analyze_error = RuntimeError("boom")

        status, stdout, stderr = self.run_cli(["analyze", str(source)])

        self.assertEqual(status, int(contracts.Exit.FAILURE))
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "afd: RuntimeError: boom\n")
        self.assertNotIn("Traceback", stderr)

    def test_unexpected_error_prints_traceback_with_verbose(self):
        source = self.out_dir / "broken.flac"
        source.write_bytes(b"audio")
        self.fakes.analyze_error = RuntimeError("boom")

        status, stdout, stderr = self.run_cli(["analyze", str(source), "-v"])

        self.assertEqual(status, int(contracts.Exit.FAILURE))
        self.assertEqual(stdout, "")
        self.assertIn("Traceback (most recent call last):", stderr)
        self.assertTrue(stderr.rstrip().endswith("RuntimeError: boom"))
        self.assertNotEqual(stderr, "afd: RuntimeError: boom\n")


if __name__ == "__main__":
    unittest.main()
