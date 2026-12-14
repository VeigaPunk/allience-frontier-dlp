"""G3 and G4: the output is the program, whole and sample for sample.

The player sends 16-bit samples of a program whose first and last sample are known exactly.
The same filter graph is rendered a second time as the reference. afd is recording before the
player starts, so every program sample reaches the recorder; with ``--pad 0`` the file must
then be the program and nothing else.
"""
from __future__ import annotations

import shlex
from typing import Any, Dict, Sequence, Tuple

from .support import (RATE, Audio, LiveCase, capture_args, live_only, player_command,
                      program_source)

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


@live_only
class RunProgramTests(LiveCase):
    """`afd run` decides when the program starts and when the recording ends, so the file has
    to be the program even when it begins and ends at full level, with no silence of its own."""

    PROGRAM = 2.0

    def capture(self, *options: str) -> Audio:
        self.load_speakers("stereo")
        output = self.artifacts / "run.flac"
        player = player_command(
            program_source("stereo", 0.0, self.PROGRAM, 0.0, amplitude=AMPLITUDE),
            "stereo", self.base, None, to_the_last_sample=True)
        guarded = 'test "$PULSE_SINK" = %s || exit 97; %s' % (
            shlex.quote(self.capture_sink), " ".join(shlex.quote(part) for part in player))
        summary = self.summary(self.cli_ok(
            ["run", "--no-listen", "--pad", "0", "--codec", "flac", "-o", str(output), "--json"]
            + list(options) + ["--", "sh", "-c", guarded]))
        self.assertEqual(summary["command_exit_status"], 0)
        audio, _probe, _manifest = self.assert_capture(output, "stereo", "exec")
        return audio

    def assert_exactly_the_program(self, audio: Audio) -> None:
        reference = self.render_reference("stereo", 0.0, self.PROGRAM, 0.0, AMPLITUDE)
        self.assertEqual(audio.frames, int(self.PROGRAM * RATE),
                         "the file is not exactly as long as the program")
        self.assert_program(audio, reference, tolerance_lsb=0.5)

    def test_wide_sink_run_is_exactly_the_program(self) -> None:
        self.assert_exactly_the_program(self.capture())

    def test_shaped_sink_run_is_exactly_the_program(self) -> None:
        self.assert_exactly_the_program(self.capture("--layout", "stereo"))
