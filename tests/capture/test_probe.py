from __future__ import annotations

import os
import unittest

from afd import capture
from afd.contracts import MissingDependency

from . import support


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tools = support.Tools(self)
        self.tools.activate()

    def test_reports_every_installed_tool_and_backend(self):
        chain = capture.probe()
        self.assertEqual(chain.ffmpeg, str(self.tools.ffmpeg))
        self.assertEqual(chain.ffmpeg_version, "6.1.1-afd-mock")
        self.assertEqual(chain.ffprobe, "ffprobe-mock")
        self.assertTrue(chain.has_pulse_input)
        self.assertEqual(chain.backends, ("ffmpeg-pulse", "parec", "pw-record"))

    def test_tools_are_found_on_path_when_not_overridden(self):
        self.tools.unset("AFD_FFMPEG", "AFD_PAREC", "AFD_PW_RECORD")
        os.environ["PATH"] = str(self.tools.bin) + os.pathsep + os.environ.get("PATH", "")
        chain = capture.probe()
        self.assertEqual(chain.ffmpeg, str(self.tools.ffmpeg))
        self.assertEqual(chain.backends, ("ffmpeg-pulse", "parec", "pw-record"))

    def test_a_build_without_the_pulse_device_records_through_the_producers(self):
        self.tools.set("MOCK_FFMPEG_PULSE", "0")
        chain = capture.probe()
        self.assertFalse(chain.has_pulse_input)
        self.assertEqual(chain.backends, ("parec", "pw-record"))

    def test_a_pulse_muxer_alone_is_not_an_input_device(self):
        self.tools.set("MOCK_FFMPEG_PULSE_LINE", "  E pulse           Pulse audio output")
        self.assertFalse(capture.probe().has_pulse_input)
        self.tools.set("MOCK_FFMPEG_PULSE_LINE", " D  pulse           Pulse audio input")
        self.assertTrue(capture.probe().has_pulse_input)

    def test_only_installed_producers_are_backends(self):
        self.tools.set("MOCK_FFMPEG_PULSE", "0")
        self.tools.set("AFD_PW_RECORD", str(self.tools.root / "missing-pw-record"))
        self.assertEqual(capture.probe().backends, ("parec",))
        self.tools.set("AFD_PAREC", str(self.tools.root / "missing-parec"))
        self.assertEqual(capture.probe().backends, ())
        self.tools.set("AFD_PW_RECORD", str(self.tools.pw_record))
        self.assertEqual(capture.probe().backends, ("pw-record",))

    def test_a_pw_record_that_cannot_write_raw_pcm_is_not_a_backend(self):
        self.tools.set("MOCK_PW_RECORD_RAW", "0")
        self.assertEqual(capture.probe().backends, ("ffmpeg-pulse", "parec"))

    def test_missing_ffmpeg_is_a_missing_dependency(self):
        self.tools.set("AFD_FFMPEG", str(self.tools.root / "no-such" / "ffmpeg"))
        with self.assertRaises(MissingDependency) as caught:
            capture.probe()
        self.assertIn("ffmpeg is not installed", str(caught.exception))

    def test_an_ffmpeg_that_fails_its_queries_reports_what_it_said(self):
        self.tools.set("MOCK_FFMPEG_FORMATS_EXIT", "1")
        self.tools.set("MOCK_FFMPEG_FORMATS_ERROR", "mock: libavdevice.so: cannot open shared object")
        with self.assertRaises(MissingDependency) as caught:
            capture.probe()
        self.assertIn("cannot open shared object", str(caught.exception))

    def test_unknown_version_does_not_break_probe(self):
        self.tools.set("MOCK_FFMPEG_VERSION_TEXT", "a custom ffmpeg build without a version line")
        chain = capture.probe()
        self.assertEqual(chain.ffmpeg_version, "unknown")
        self.assertEqual(chain.backends, ("ffmpeg-pulse", "parec", "pw-record"))


if __name__ == "__main__":
    unittest.main()
