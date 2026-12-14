import contextlib
import io
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import afd
from afd import cli
from afd.contracts import Toolchain

from .scratch import scratch_root


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.environ = mock.patch.dict(os.environ, {
            "AFD_CONFIG": str(scratch_root("doctor-tests") / "no-config"),
        }, clear=False)
        self.environ.start()
        self.addCleanup(self.environ.stop)

    def run_doctor(self, toolchain, sinks_error=None):
        capture = types.ModuleType("afd.capture")
        capture.probe = mock.Mock(return_value=toolchain)
        server = types.ModuleType("afd.server")
        if sinks_error is None:
            server.list_sinks = mock.Mock(return_value=[])
        else:
            server.list_sinks = mock.Mock(side_effect=sinks_error)
        stdout = io.StringIO()
        # `from . import capture` takes the attribute of the afd package when the real
        # package was imported earlier in the process, so both places are replaced.
        with mock.patch.dict(sys.modules, {"afd.capture": capture, "afd.server": server}), \
                mock.patch.object(afd, "capture", capture, create=True), \
                mock.patch.object(afd, "server", server, create=True):
            with contextlib.redirect_stdout(stdout):
                status = cli.main(["doctor", "--json"])
        return status, json.loads(stdout.getvalue())

    def test_ready_toolchain_and_server(self):
        status, report = self.run_doctor(Toolchain(
            ffmpeg="ffmpeg", ffmpeg_version="9.0", ffprobe="ffprobe",
            has_pulse_input=True, backends=("ffmpeg-pulse",),
        ))
        self.assertEqual(status, 0)
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["server"], {"ok": True, "sinks": 0})
        self.assertEqual(report["toolchain"]["backends"], ["ffmpeg-pulse"])

    def test_missing_backend_names_a_package_and_exit_code(self):
        status, report = self.run_doctor(Toolchain(
            ffmpeg="ffmpeg", ffmpeg_version="9.0", ffprobe="ffprobe",
            has_pulse_input=False, backends=(),
        ))
        self.assertEqual(status, 5)
        self.assertTrue(report["missing"])
        for missing in report["missing"]:
            self.assertIn("package", missing)


if __name__ == "__main__":
    unittest.main()
