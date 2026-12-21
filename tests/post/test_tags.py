"""Tags written into an output, and outputs checked against their manifests."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
