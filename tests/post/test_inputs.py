"""What `analyze` and `process` say about an input they cannot work on.

The error class decides the exit code the user sees. "There is nothing to
capture from here" (no such file, a file without audio) is `TargetNotFound`;
`CaptureFailed` means a tool broke on audio that is there.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from afd import contracts
from afd.post import analyze, process
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-input-tests")
FFMPEG = contracts.tool("ffmpeg")
FFPROBE = contracts.tool("ffprobe")
HAVE_TOOLS = shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None
FAILING_FFMPEG = Path(__file__).resolve().parent / "mock" / "ffmpeg-fails"


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class InputTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="inputs-", dir=str(SCRATCH)))
        self.addCleanup(shutil.rmtree, str(self.work), ignore_errors=True)

    def lavfi(self, name, source, *arguments):
        path = self.work / name
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", source] + list(arguments) + [str(path)],
            check=True,
        )
        return path

    def assert_refused(self, path, *fragments):
        """Both entry points raise TargetNotFound naming the file; nothing is written."""
        before = sorted(item.name for item in self.work.iterdir())
        calls = (
            lambda: analyze(path),
            lambda: process(path, self.work / "out.flac", contracts.PostOptions(), {}),
        )
        for call in calls:
            with self.assertRaises(contracts.TargetNotFound) as raised:
                call()
            message = str(raised.exception)
            self.assertIn(str(path), message)
            for fragment in fragments:
                self.assertIn(fragment, message)
            self.assertEqual(raised.exception.exit_code, contracts.Exit.NOT_FOUND)
        self.assertEqual(sorted(item.name for item in self.work.iterdir()), before)

    def test_text_file_has_no_audio_stream(self):
        path = self.work / "notes.txt"
        path.write_text("not audio at all\n" * 200, encoding="utf-8")
        self.assert_refused(path, "no audio stream")

    def test_empty_file_has_no_audio_stream(self):
        path = self.work / "empty.wav"
        path.write_bytes(b"")
        self.assert_refused(path, "no audio stream")

    def test_video_without_audio_has_no_audio_stream(self):
        path = self.lavfi("silent-film.nut", "color=c=black:s=16x16:r=5:d=0.4",
                          "-c:v", "rawvideo", "-f", "nut")
        self.assert_refused(path, "no audio stream")

    def test_missing_path_and_directory_are_not_found(self):
        self.assert_refused(self.work / "absent.wav", "no such file")
        folder = self.work / "folder.wav"
        folder.mkdir()
        self.assert_refused(folder, "not a file")

    def test_audio_beside_video_is_still_found(self):
        path = self.work / "film.nut"
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "color=c=black:s=16x16:r=5:d=0.5",
             "-f", "lavfi", "-i", "sine=f=440:r=8000:d=0.5",
             "-c:v", "rawvideo", "-c:a", "pcm_s16le", "-f", "nut", str(path)],
            check=True,
        )
        analysis = analyze(path)
        self.assertEqual(analysis.rate, 8000)
        self.assertEqual(analysis.layout, "mono")
        self.assertEqual(len(analysis.sections), 1)

    def test_tool_failing_on_real_audio_is_a_capture_failure(self):
        path = self.lavfi("tone.wav", "sine=f=440:r=8000:d=0.5", "-c:a", "pcm_s16le")
        self.assertEqual(analyze(path).rate, 8000)
        with mock.patch.dict(os.environ, {"AFD_FFMPEG": str(FAILING_FFMPEG)}):
            for call in (
                lambda: analyze(path),
                lambda: process(path, self.work / "out.wav",
                                contracts.PostOptions(codec="wav"), {}),
            ):
                with self.assertRaises(contracts.CaptureFailed) as raised:
                    call()
                self.assertIn("decoder failed", str(raised.exception))
        self.assertFalse((self.work / "out.wav").exists())

    def test_absent_ffprobe_is_a_missing_dependency(self):
        path = self.lavfi("tone.wav", "sine=f=440:r=8000:d=0.5", "-c:a", "pcm_s16le")
        with mock.patch.dict(os.environ,
                             {"AFD_FFPROBE": str(self.work / "no-such-ffprobe")}):
            with self.assertRaises(contracts.MissingDependency):
                analyze(path)


if __name__ == "__main__":
    unittest.main()
