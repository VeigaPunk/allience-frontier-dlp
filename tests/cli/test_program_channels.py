"""Which channels of a wide capture reach the output file, and what the user is told.

In `system` and `exec` mode the capture sink is created before the program is known, so it is
7.1 and the master can hold channels nothing played. These tests drive the real command line
with fake audio packages and check the `PostOptions.select` the CLI hands to post-processing
for the streams the tap reports, and that warnings from every stage reach the user as plain
lines, the JSON document and the manifest context.
"""
from __future__ import annotations

import json
import sys

from afd import contracts, formats

from .test_commands import RATE, _CliCase, _stream

SEVEN_ONE = formats.LAYOUTS["7.1"]


def _program(layout, **overrides):
    channels = formats.layout_channels(layout) if layout else ()
    values = {
        "channels": channels,
        "channel_map": formats.ff_to_pulse_map(channels) if channels else ("aux0", "aux1"),
        "spec": contracts.SampleSpec("s16le", RATE, len(channels) or 2),
    }
    values.update(overrides)
    return _stream(**values)


class _WideTapCase(_CliCase):
    def setUp(self):
        super().setUp()
        tap = self.fakes.tap
        tap.mode = "system"
        tap.source = "afd_sink-test.monitor"
        tap.sink_name = "afd_sink-test"
        tap.spec = contracts.SampleSpec("float32le", RATE, len(SEVEN_ONE))
        tap.channels = SEVEN_ONE
        self._captures = 0

    def capture(self, argv, streams):
        """Run one capture; return the PostOptions post-processing got and the JSON document."""
        self.fakes.tap._streams = tuple(streams)
        self._captures += 1
        out = self.out_dir / ("capture-%d.flac" % self._captures)
        payload, _ = self.json_cli(list(argv) + ["-o", str(out), "--json"])
        return self.fakes.post_calls[-1][2], payload


class ProgramChannelTests(_WideTapCase):
    def test_stereo_program_on_the_wide_sink_keeps_stereo(self):
        options, payload = self.capture(["record", "--system"], [_program("stereo")])

        self.assertEqual(options.select, "stereo")
        self.assertEqual(payload["select"], "stereo")
        # The recorder still takes every channel of the sink; narrowing happens afterwards.
        self.assertEqual(self.fakes.capture_requests[-1].channels, SEVEN_ONE)
        self.assertEqual(payload["capture"]["layout"], "7.1")

    def test_side_surround_program_keeps_its_side_channels(self):
        options, _ = self.capture(["record", "--system"], [_program("5.1(side)")])
        self.assertEqual(options.select, "5.1(side)")

    def test_back_surround_program_keeps_its_back_channels(self):
        options, _ = self.capture(["record", "--system"], [_program("5.1")])
        self.assertEqual(options.select, "5.1")

    def test_full_width_program_is_left_alone(self):
        options, payload = self.capture(["record", "--system"], [_program("7.1")])
        self.assertIsNone(options.select)
        self.assertIsNone(payload["select"])

    def test_several_programs_keep_the_union_in_master_order(self):
        options, _ = self.capture(
            ["record", "--system"],
            [_program("stereo"), _program("5.1(side)", index=8), _program("stereo", index=9)],
        )
        self.assertEqual(options.select, "5.1(side)")

        options, _ = self.capture(
            ["record", "--system"], [_program("mono", index=3), _program("stereo", index=4)]
        )
        self.assertEqual(options.select, "3.0", "union of FC and FL+FR in the master's order")

    def test_run_mode_narrows_like_system_mode(self):
        self.fakes.tap.mode = "exec"
        self.fakes.record_wait_for_stop = True
        # `run` takes its command after the options, so this argv is built by hand.
        self.fakes.tap._streams = (_program("stereo"),)
        out = self.out_dir / "run.flac"
        payload, _ = self.json_cli(["run", "-o", str(out), "--json", "--", sys.executable, "-c", "pass"])
        options = self.fakes.post_calls[-1][2]

        self.assertEqual(self.fakes.tap_requests[-1].mode, "exec")
        self.assertIsNone(self.fakes.tap_requests[-1].layout)
        self.assertEqual(options.select, "stereo")
        self.assertEqual(payload["select"], "stereo")

    def test_explicit_fold_downmix_or_layout_decides_instead(self):
        stereo = [_program("stereo")]
        options, _ = self.capture(["record", "--system", "--fold"], stereo)
        self.assertIsNone(options.select)
        self.assertTrue(options.fold)

        options, _ = self.capture(["record", "--system", "--downmix", "stereo"], stereo)
        self.assertIsNone(options.select)
        self.assertEqual(options.downmix, "stereo")

        options, _ = self.capture(["record", "--system", "--layout", "7.1"], stereo)
        self.assertIsNone(options.select)

    def test_nothing_is_dropped_when_the_program_is_unknown(self):
        options, _ = self.capture(["record", "--system"], [])
        self.assertIsNone(options.select, "no stream was seen")

        options, _ = self.capture(["record", "--system"], [_program("stereo"), _program(None, index=9)])
        self.assertIsNone(options.select, "one stream has no nameable channels")

        options, _ = self.capture(["record", "--system"], [_program("FL+FR+TFL+TFR")])
        self.assertIsNone(options.select, "the program has channels the master lacks")

    def test_a_sink_the_program_shaped_is_never_narrowed(self):
        stereo = [_program("stereo")]
        self.fakes.tap.mode = "monitor"
        options, _ = self.capture(["record", "--sink", "speakers"], stereo)
        self.assertIsNone(options.select, "a monitor capture records what the device gets")

        self.fakes.tap.mode = "isolate"
        options, _ = self.capture(["record", "--app", "player"], stereo)
        self.assertIsNone(options.select)

    def test_select_option_is_passed_through_in_every_mode(self):
        options, payload = self.capture(["record", "--system", "--select", "5.1"], [_program("stereo")])
        self.assertEqual(options.select, "5.1")
        self.assertEqual(payload["select"], "5.1")

        options, _ = self.capture(["record", "--sink", "speakers", "--select", "FL+FR+LFE"], [])
        self.assertEqual(options.select, "FL+FR+LFE")

    def test_select_reaches_trim_and_is_validated(self):
        source = self.out_dir / "wide.flac"
        source.write_bytes(b"audio")
        status, _, stderr = self.run_cli(["trim", str(source), "--select", "stereo"])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(self.fakes.post_calls[-1][2].select, "stereo")

        status, stdout, stderr = self.run_cli(["trim", str(source), "--select", "sideways", "-o", "x.flac"])
        self.assertEqual(status, int(contracts.Exit.USAGE))
        self.assertEqual(stdout, "")
        self.assertIn("sideways", stderr)

    def test_human_summary_names_the_captured_and_the_kept_layout(self):
        self.fakes.tap._streams = (_program("stereo"),)
        status, stdout, stderr = self.run_cli(["record", "--system", "-o", str(self.out_dir / "human.flac")])
        self.assertEqual(status, 0, stderr)
        self.assertRegex(stdout, r"(?m)^captured: .* of 7\.1 at 48000 Hz")
        self.assertRegex(stdout, r"(?m)^kept channels: +stereo")
        self.assertRegex(stdout, r"(?m)^layout: +stereo declared, stereo effective")


class WarningTests(_WideTapCase):
    TAP = "PulseAudio may remix the program before it reaches the capture sink"
    RECORDER = "2 overruns while recording"
    RESTORE = "stream 7 disappeared before it could be moved back"
    POST = "resampled 44100 Hz to 48000 Hz: Opus only writes 48 kHz"

    def _degraded(self):
        self.fakes.tap.warnings = (self.TAP,)
        self.fakes.record_warnings = (self.RECORDER,)
        self.fakes.tap.restore_warnings = (self.RESTORE,)
        self.fakes.post_warnings = (self.POST,)
        return [self.TAP, self.RECORDER, self.RESTORE, self.POST]

    def assert_plain(self, stderr, expected):
        self.assertEqual(stderr.splitlines(), ["afd: warning: " + text for text in expected])
        self.assertNotIn("RuntimeWarning", stderr)
        self.assertNotIn(".py", stderr)

    def test_every_stage_warns_in_json_stderr_and_manifest_context(self):
        expected = self._degraded()
        out = self.out_dir / "degraded.flac"

        status, stdout, stderr = self.run_cli(["record", "--system", "-o", str(out), "--json"])

        self.assertEqual(status, 0, stderr)
        self.assert_plain(stderr, expected)
        self.assertEqual(len(stdout.splitlines()), 1, "--json must print the document only")
        payload = json.loads(stdout)
        self.assertEqual(payload["warnings"], expected)
        self.assertEqual(payload["source"]["warnings"], [self.TAP])
        self.assertEqual(payload["capture"]["warnings"], [self.RECORDER])
        self.assertEqual(payload["restore"]["warnings"], [self.RESTORE])
        context = self.fakes.post_calls[0][3]
        self.assertEqual(list(context["source"]["warnings"]), [self.TAP])
        self.assertEqual(list(context["capture"]["warnings"]), [self.RECORDER])

    def test_human_summary_keeps_warnings_on_stderr(self):
        expected = self._degraded()
        status, stdout, stderr = self.run_cli(["record", "--system", "-o", str(self.out_dir / "human.flac")])

        self.assertEqual(status, 0, stderr)
        self.assert_plain(stderr, expected)
        self.assertNotIn("afd: warning", stdout)
        self.assertTrue(stdout.startswith("captured:"))

    def test_a_warning_two_stages_report_is_shown_once(self):
        self.fakes.tap.warnings = (self.TAP,)
        self.fakes.post_warnings = (self.TAP, self.POST, self.POST)
        status, _, stderr = self.run_cli(["record", "--system", "-o", str(self.out_dir / "once.flac"), "-q"])

        self.assertEqual(status, 0, stderr)
        self.assert_plain(stderr, [self.TAP, self.POST])

    def test_warnings_are_not_lost_when_post_processing_fails(self):
        self.fakes.tap.warnings = (self.TAP,)
        self.fakes.post_warnings = (self.POST,)
        self.fakes.post_error = contracts.AfdError("encoder refused the layout")

        status, stdout, stderr = self.run_cli(["record", "--system", "-o", str(self.out_dir / "failed.flac")])

        self.assertEqual(status, int(contracts.Exit.FAILURE))
        self.assertEqual(stdout, "")
        lines = stderr.splitlines()
        self.assertEqual(lines[:2], ["afd: warning: " + self.TAP, "afd: warning: " + self.POST])
        self.assertEqual(lines[-1], "afd: encoder refused the layout")

    def test_trim_reports_post_warnings_plainly(self):
        source = self.out_dir / "input.flac"
        source.write_bytes(b"audio")
        self.fakes.post_warnings = (self.POST,)

        status, stdout, stderr = self.run_cli(["trim", str(source), "--json"])

        self.assertEqual(status, 0, stderr)
        self.assert_plain(stderr, [self.POST])
        self.assertEqual(json.loads(stdout)["warnings"], [self.POST])

    def test_analyze_reports_warnings_plainly(self):
        source = self.out_dir / "input.flac"
        source.write_bytes(b"audio")
        self.fakes.post_warnings = ("loudness could not be measured: the file is shorter than 400 ms",)

        status, stdout, stderr = self.run_cli(["analyze", str(source)])

        self.assertEqual(status, 0, stderr)
        self.assert_plain(stderr, list(self.fakes.post_warnings))
        self.assertIn("stereo declared, stereo effective", stdout)
