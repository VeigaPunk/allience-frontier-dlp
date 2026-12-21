"""Outputs as files: their tags, their check against the manifest, what a failure leaves."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

from afd import contracts
from afd.contracts import PostOptions, TargetNotFound, UsageError
from afd.post import process, verify
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-tags")
FFMPEG = contracts.tool("ffmpeg")
HAVE_TOOLS = bool(shutil.which(FFMPEG) and shutil.which(contracts.tool("ffprobe")))
TAGS = (("title", "Quartet = No. 1; \u201cop. 7\u201d"), ("artist", "Someone"))


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class OutputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="tags-", dir=str(SCRATCH)))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.master = self.root / "master.wav"
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=48000:duration=0.5", str(self.master)], check=True)

    def write(self, codec="flac", **options):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            output, = process(self.master, self.root / codec, PostOptions(codec=codec, **options), {})
        return output, [str(item.message) for item in caught if item.category is RuntimeWarning]

    def test_tags_are_written_and_recorded(self):
        for codec in ("flac", "wav", "wavpack", "alac"):
            with self.subTest(codec=codec):
                output, messages = self.write(codec, tags=TAGS)
                self.assertEqual(messages, [])
                manifest = json.loads(output.manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest["output"]["tags"], dict(TAGS))

    def test_a_tag_the_container_drops_is_reported(self):
        _output, messages = self.write("wav", tags=TAGS + (("mood", "calm"),))
        self.assertEqual(len(messages), 1)
        self.assertIn("does not hold the tag mood", messages[0])

    def test_a_raw_stream_refuses_tags(self):
        with self.assertRaisesRegex(UsageError, "cannot hold tags"):
            self.write("ac3", tags=TAGS)

    def test_verify_tells_an_intact_file_from_a_damaged_one(self):
        output, _ = self.write()
        self.assertEqual(verify(output.path), [])
        data = bytearray(output.path.read_bytes())
        data[-1] ^= 1
        output.path.write_bytes(bytes(data))
        self.assertIn("SHA-256", verify(output.path)[0])
        output.path.write_bytes(bytes(data[:-1]))
        self.assertIn("bytes", verify(output.path)[0])

    def test_verify_needs_a_file_and_a_manifest(self):
        output, _ = self.write()
        output.manifest_path.write_text("[]", encoding="utf-8")
        self.assertIn("not a manifest", verify(output.path)[0])
        output.manifest_path.unlink()
        with self.assertRaises(TargetNotFound):
            verify(output.path)
        with self.assertRaises(TargetNotFound):
            verify(self.root / "absent.flac")

    def encoder_that(self, action):
        """An ffmpeg that does `action` once it has encoded an output."""
        path = self.root / "ffmpeg"
        path.write_text('#!/bin/sh\ncase " $* " in *" -y "*) "%s" "$@"; %s;; esac\nexec "%s" "$@"\n'
                        % (shutil.which(FFMPEG), action, shutil.which(FFMPEG)), encoding="utf-8")
        path.chmod(0o755)
        return {"AFD_FFMPEG": str(path)}

    def test_a_killed_run_leaves_no_file_under_the_name_of_the_output(self):
        output = self.root / "out" / "take.flac"
        script = ("import sys; from pathlib import Path; from afd.contracts import PostOptions; "
                  "from afd.post import process; "
                  "process(Path(sys.argv[1]), Path(sys.argv[2]), PostOptions(), {})")
        repository = str(Path(__file__).resolve().parents[2])
        killed = subprocess.run([sys.executable, "-c", script, str(self.master), str(output)], cwd=repository,
                                env=dict(os.environ, **self.encoder_that("kill -9 $PPID")))
        self.assertEqual(killed.returncode, -signal.SIGKILL)
        self.assertNotEqual(list(output.parent.iterdir()), [])     # it was killed after encoding
        self.assertFalse(output.exists())

    def test_a_failed_encode_leaves_what_was_there(self):
        output = self.root / "flac.flac"
        output.write_bytes(b"an earlier take")
        before = sorted(self.root.iterdir())
        with mock.patch.dict(os.environ, self.encoder_that("exit 1")):
            with self.assertRaises(contracts.CaptureFailed):
                self.write()
        self.assertEqual(output.read_bytes(), b"an earlier take")
        self.assertEqual(sorted(self.root.iterdir()), sorted(before + [self.root / "ffmpeg"]))


if __name__ == "__main__":
    unittest.main()
