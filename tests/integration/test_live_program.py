"""G3 and G4: the output is the program, whole and sample for sample.

The player sends 16-bit samples of a program whose first and last sample are known exactly.
The same filter graph is rendered a second time as the reference. afd is recording before the
player starts, so every program sample reaches the recorder; with ``--pad 0`` the file must
then be the program and nothing else.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from .support import RATE, Audio, LiveCase, capture_args, live_only

LEAD = 1.0
TAIL = 2.0
AMPLITUDE = 0.5


@live_only
class ProgramTests(LiveCase):
    def capture(self, program: float) -> Tuple[Audio, Dict[str, Any], Dict[str, Any]]:
        self.load_speakers("stereo")
        output = self.artifacts / "program.flac"
        running = self.cli_background(capture_args(
            "record", ["--sink", self.speakers], output, "--pad", "0", "--stop-after-silence", "0.7"))
        self.wait_recording(self.speakers + ".monitor", running)
        self.start_player("stereo", lead=LEAD, program=program, tail=TAIL, amplitude=AMPLITUDE)
        self.finish(running)
        return self.assert_capture(output, "stereo", "monitor")

    def test_trimmed_output_is_the_whole_program_and_nothing_else(self) -> None:
        """G3: the program's own length within 10 ms, no program sample missing."""
        program = 2.0
        audio, _probe, manifest = self.capture(program)
        reference = self.render_reference("stereo", LEAD, program, TAIL, AMPLITUDE)

        self.assert_program(audio, reference, tolerance_lsb=0.5)
        frames = int(round(program * RATE))
        self.assertLessEqual(abs(audio.frames - frames), int(0.010 * RATE))
        trim = manifest["trim"]
        self.assertEqual(trim["end_sample"] - trim["start_sample"], audio.frames,
                         "the manifest does not describe the file")
        self.assertGreater(trim["start_sample"], 0, "no leading silence was captured, so none was trimmed")

    def test_flac_holds_the_played_samples_at_the_source_rate(self) -> None:
        """G4: every played sample comes back exactly; the rate is the source rate."""
        program = 1.5
        audio, probe, _manifest = self.capture(program)
        reference = self.render_reference("stereo", LEAD, program, TAIL, AMPLITUDE)

        self.assertEqual(probe["rate"], RATE)
        self.assertGreaterEqual(probe["bits"], 16, "FLAC dropped bits of a 16-bit program")
        # Less than half a step of the player's 16 bits: the samples are the ones played.
        self.assert_program(audio, reference, tolerance_lsb=0.5)
