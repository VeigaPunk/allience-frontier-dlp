"""Ctrl-C in a terminal ends a foreground capture cleanly and the file is written.

The recorder's processes run in a session of their own, so the interrupt a terminal sends to
its foreground process group reaches only afd. afd has to pass the stop on, wait for the
recorder to finish the master, restore the server and still post-process.
"""
from __future__ import annotations

import time

from .support import RATE, LiveCase, live_only


@live_only
class TerminalTests(LiveCase):
    def test_one_interrupt_finishes_the_capture_and_writes_the_file(self) -> None:
        self.load_speakers("stereo")
        before = self.server_state()
        output = self.artifacts / "interrupted.flac"
        terminal = self.cli_terminal(
            ["record", "--sink", self.speakers, "--codec", "flac", "-o", output])
        self.wait_recording(self.speakers + ".monitor", terminal)

        # A program much longer than the test: only the interrupt can end this capture.
        player = self.start_player("stereo", lead=0.5, program=60.0, tail=0.0, amplitude=0.2)
        time.sleep(3.0)
        terminal.press_interrupt()
        try:
            returncode = terminal.wait(timeout=60)
        except Exception:
            self.fail("afd did not exit after Ctrl-C\n%s" % terminal.text())
        said = terminal.text()

        self.assertEqual(returncode, 0, said)
        self.assertFalse(self.recorder_attached(self.speakers + ".monitor"),
                         "the recorder outlived afd")
        self.assertIsNone(player.process.poll(), "the interrupt reached the player")
        audio, _probe, manifest = self.assert_capture(output, "stereo", "monitor")
        self.assertGreater(audio.frames, 1.5 * RATE, "the file does not hold what was recorded")
        self.assertEqual(manifest["capture"]["stop_reason"], "stop-event")
        # What a user sees: the live status line while recording, then the summary.
        self.assertIn("heard audio: yes", said)
        self.assertIn(str(output), said)
        self.assertNotIn("Traceback", said)
        self.assertEqual(list(self.artifacts.glob("afd-master-*")), [], "the master was not cleaned up")

        self._terminate(player.process)
        self.wait_stream_gone(self.base)
        self.assert_state_restored(before)
