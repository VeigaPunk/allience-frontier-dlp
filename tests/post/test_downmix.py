"""Explicit downmix, clipping and lossy-rate conversion tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path

from afd import contracts
from afd.post import process

SCRATCH = Path("/fast/scratch/afdlp/post/downmix-tests")
HAVE_TOOLS = shutil.which(contracts.tool("ffmpeg")) and shutil.which(contracts.tool("ffprobe"))


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class DownmixTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="downmix-", dir=str(SCRATCH)))

    def tearDown(self):
        shutil.rmtree(str(self.work), ignore_errors=True)

    def synthesize(self, expression, layout, rate=48000, duration=0.2):
        path = self.work / (layout.replace(".", "_") + ".wav")
        subprocess.run([
            contracts.tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i",
            "aevalsrc=exprs=%s:s=%d:channel_layout=%s:duration=%s" % (
                expression, rate, layout, duration),
            "-c:a", "pcm_s16le", "-y", str(path),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return path

    def test_downmix_uses_stereo_and_reports_float_domain_clipping(self):
        master = self.synthesize("0.9|0.9|0.9|0.9|0.9|0.9", "5.1")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = process(
                master, self.work / "mix.wav",
                contracts.PostOptions(codec="wav", trim=False, downmix="stereo"), {},
            )
        self.assertEqual(output.layout, "stereo")
        self.assertEqual(output.rate, 48000)
        manifest = json.loads(Path(str(output.path) + ".json").read_text(encoding="utf-8"))
        messages = manifest["output"]["warnings"]
        self.assertTrue(any("downmix exceeds full scale" in message for message in messages))
        self.assertTrue(any("downmix exceeds full scale" in str(item.message) for item in caught))
        probe = json.loads(subprocess.run([
            contracts.tool("ffprobe"), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=channels,channel_layout,sample_rate", "-of", "json",
            str(output.path),
        ], check=True, stdout=subprocess.PIPE).stdout)["streams"][0]
        self.assertEqual(probe["channels"], 2)
        self.assertEqual(probe.get("channel_layout", "stereo"), "stereo")
        self.assertEqual(int(probe["sample_rate"]), 48000)

    def test_ac3_rate_exception_is_explicit_and_does_not_change_source(self):
        master = self.synthesize("0.1*sin(2*PI*997*t)", "mono", rate=8000)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = process(
                master, self.work / "rate.ac3",
                contracts.PostOptions(codec="ac3", trim=False), {},
            )
        self.assertEqual(output.rate, 32000)
        manifest = json.loads(Path(str(output.path) + ".json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["output"]["source_rate"], 8000)
        self.assertEqual(manifest["output"]["rate"], 32000)
        self.assertTrue(any("resampled 8000 Hz to 32000 Hz" in message
                            for message in manifest["output"]["warnings"]))
        self.assertTrue(any("resampled 8000 Hz to 32000 Hz" in str(item.message)
                            for item in caught))

    def test_multichannel_layout_too_large_for_ac3_names_alternatives(self):
        master = self.synthesize("0.1|0.1|0.1|0.1|0.1|0.1|0.1|0.1", "7.1")
        with self.assertRaises(contracts.UsageError) as caught:
            process(master, self.work / "refused.ac3",
                    contracts.PostOptions(codec="ac3", trim=False), {})
        message = str(caught.exception)
        self.assertIn("7.1", message)
        self.assertIn("without remixing", message)
        self.assertIn("flac", message)
        self.assertIn("wav", message)
        self.assertFalse((self.work / "refused.ac3").exists())


if __name__ == "__main__":
    unittest.main()
