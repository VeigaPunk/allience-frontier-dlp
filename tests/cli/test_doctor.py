"""`afd doctor`: what it calls missing, what it calls optional, and its exit code."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import types
import unittest
from unittest import mock

import afd
from afd import cli
from afd.contracts import Exit, MissingDependency, SampleSpec, Sink, Toolchain

from ..scratch import scratch_root

EVERYTHING = ("ffmpeg", "ffprobe", "pactl", "parec", "pw-record", "pw-dump", "pw-cli",
              "pw-metadata", "notify-send")


def _toolchain(**changes):
    values = dict(ffmpeg="/usr/bin/ffmpeg", ffmpeg_version="9.0", ffprobe="/usr/bin/ffprobe",
                  has_pulse_input=True, backends=("ffmpeg-pulse",))
    values.update(changes)
    return Toolchain(**values)


def _sink(name, is_default):
    return Sink(index=1, name=name, description=name, spec=SampleSpec("float32le", 48000, 2),
                channels=("FL", "FR"), channel_map=("front-left", "front-right"),
                monitor_source=name + ".monitor", state="IDLE", is_default=is_default)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        environ = mock.patch.dict(os.environ, {
            "AFD_CONFIG": str(scratch_root("doctor-tests") / "no-config"),
        }, clear=False)
        environ.start()
        self.addCleanup(environ.stop)

    def run_doctor(self, toolchain=None, probe_error=None, sinks=(), sinks_error=None,
                   installed=EVERYTHING, server_name="PulseAudio (on PipeWire 1.2.7)", argv=("--json",)):
        capture = types.ModuleType("afd.capture")
        capture.probe = mock.Mock(return_value=toolchain or _toolchain(), side_effect=probe_error)
        server = types.ModuleType("afd.server")
        server.list_sinks = mock.Mock(return_value=list(sinks), side_effect=sinks_error)

        def which(name):
            base = os.path.basename(name)
            return "/usr/bin/" + base if base in installed else None

        stdout = io.StringIO()
        # `from . import capture` takes the attribute of the afd package when the real
        # package was imported earlier in the process, so both places are replaced.
        with mock.patch.dict(sys.modules, {"afd.capture": capture, "afd.server": server}), \
                mock.patch.object(afd, "capture", capture, create=True), \
                mock.patch.object(afd, "server", server, create=True), \
                mock.patch.object(cli.shutil, "which", which), \
                mock.patch.object(cli, "_server_name", return_value=server_name), \
                contextlib.redirect_stdout(stdout):
            status = cli.main(["doctor"] + list(argv))
        return status, stdout.getvalue()

    def report(self, **arguments):
        status, text = self.run_doctor(**arguments)
        return status, json.loads(text)

    def test_complete_installation_is_ready(self):
        status, report = self.report(sinks=[_sink("speakers", True), _sink("hdmi", False)])
        self.assertEqual(status, int(Exit.OK))
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["optional"], [])
        self.assertEqual(report["server"], {
            "ok": True, "name": "PulseAudio (on PipeWire 1.2.7)", "sinks": 2, "default_sink": "speakers",
        })
        self.assertEqual(report["toolchain"]["backends"], ["ffmpeg-pulse"])

    def test_missing_optional_tools_are_named_but_do_not_fail(self):
        status, report = self.report(installed=("ffmpeg", "ffprobe", "pactl"))
        self.assertEqual(status, int(Exit.OK))
        self.assertEqual(report["missing"], [])
        self.assertEqual([entry["tool"] for entry in report["optional"]],
                         ["parec", "pw-record", "pw-dump", "pw-cli", "pw-metadata", "notify-send"])
        for entry in report["optional"]:
            self.assertTrue(entry["package"] and entry["purpose"])

    def test_pipewire_tools_are_not_asked_for_on_pulseaudio(self):
        _status, report = self.report(installed=("ffmpeg", "ffprobe", "pactl"), server_name="pulseaudio")
        self.assertEqual([entry["tool"] for entry in report["optional"]], ["parec", "notify-send"])

    def test_no_capture_backend_is_a_missing_dependency(self):
        status, report = self.report(toolchain=_toolchain(has_pulse_input=False, backends=()))
        self.assertEqual(status, int(Exit.MISSING_DEP))
        self.assertEqual([entry["tool"] for entry in report["missing"]], ["a capture backend"])
        self.assertIn("parec", report["missing"][0]["package"])

    def test_ffmpeg_without_pulse_input_is_fine_when_another_backend_exists(self):
        status, report = self.report(toolchain=_toolchain(has_pulse_input=False, backends=("parec",)))
        self.assertEqual(status, int(Exit.OK))
        self.assertEqual(report["missing"], [])

    def test_missing_ffmpeg_ffprobe_and_pactl_are_each_named(self):
        status, report = self.report(
            probe_error=MissingDependency("ffmpeg is not installed or not on PATH"),
            sinks_error=MissingDependency("pactl was not found"),
            installed=(),
        )
        self.assertEqual(status, int(Exit.MISSING_DEP))
        self.assertEqual([entry["tool"] for entry in report["missing"]], ["ffmpeg", "pactl"])
        self.assertFalse(report["server"]["ok"])

        status, report = self.report(installed=tuple(name for name in EVERYTHING if name != "ffprobe"))
        self.assertEqual(status, int(Exit.MISSING_DEP))
        self.assertEqual([entry["tool"] for entry in report["missing"]], ["ffprobe"])

    def test_unreachable_server_is_not_blamed_on_pactl(self):
        status, report = self.report(sinks_error=MissingDependency("connection refused"))
        self.assertEqual(status, int(Exit.MISSING_DEP))
        self.assertEqual([entry["tool"] for entry in report["missing"]], ["a running audio server"])
        self.assertEqual(report["server"], {"ok": False, "error": "connection refused"})

    def test_human_report_names_what_to_install(self):
        status, text = self.run_doctor(
            sinks_error=MissingDependency("pactl was not found"),
            installed=("ffmpeg", "ffprobe"), argv=(),
        )
        self.assertEqual(status, int(Exit.MISSING_DEP))
        self.assertRegex(text, r"(?m)^MISSING: +pactl; install pulseaudio-utils")
        self.assertIn("cannot capture", text.splitlines()[-1])

        status, text = self.run_doctor(sinks=[_sink("speakers", True)], argv=())
        self.assertEqual(status, int(Exit.OK))
        self.assertNotIn("MISSING", text)
        self.assertRegex(text, r"(?m)^audio server: +PulseAudio \(on PipeWire 1\.2\.7\); 1 sink, default speakers$")
        self.assertEqual(text.splitlines()[-1], "afd is ready to capture.")


if __name__ == "__main__":
    unittest.main()
