"""Behavior of afd.config and the documented configuration precedence.

Every lookup uses an explicit environ mapping whose XDG_CONFIG_HOME lives in a
temporary directory, so the developer's own configuration never influences a test.
"""
import dataclasses
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from afd.cli import parse_args
from afd.config import CONFIG_KEYS, as_bool, config_path, load_config
from afd.contracts import TapRequest, UsageError

from .scratch import scratch_root

SCRATCH_ROOT = scratch_root("config-tests")


class _ConfigTestCase(unittest.TestCase):
    def setUp(self):
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="config-", dir=str(SCRATCH_ROOT)))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.xdg = self.root / "xdg"
        self.xdg.mkdir()
        self.env = {"XDG_CONFIG_HOME": str(self.xdg)}
        self.warnings = []

    def config_file(self, text):
        path = self.xdg / "afd" / "config"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def load(self, environ=None):
        mapping = dict(self.env) if environ is None else environ
        return load_config(mapping, self.warnings.append)

    def parse(self, *argv, environ=None):
        mapping = dict(self.env) if environ is None else environ
        return parse_args(list(argv), environ=mapping, warn=self.warnings.append)


class ConfigPathTests(_ConfigTestCase):
    def test_xdg_config_home_selects_the_file(self):
        self.assertEqual(
            config_path(self.env), self.xdg / "afd" / "config"
        )

    def test_afd_config_wins_over_xdg_config_home(self):
        explicit = self.root / "custom.conf"
        mapping = {
            "AFD_CONFIG": str(explicit),
            "XDG_CONFIG_HOME": str(self.xdg),
        }
        self.assertEqual(config_path(mapping), explicit)

    def test_home_fallback_and_tilde_expansion(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(
                config_path({}), self.root / ".config" / "afd" / "config"
            )
            self.assertEqual(
                config_path({"AFD_CONFIG": "~/custom.conf"}),
                self.root / "custom.conf",
            )


class LoadConfigTests(_ConfigTestCase):
    def test_missing_file_is_empty_and_silent(self):
        self.assertEqual(self.load(), {})
        self.assertEqual(self.warnings, [])

    def test_parses_plain_key_value_data(self):
        path = self.config_file(
            "# a comment\n"
            "\n"
            "AFD_CODEC = wav\n"
            "export AFD_APP='Fire fox'\n"
            'AFD_OUTPUT="my out.flac"\n'
            "AFD_BITRATE=  320k  \n"
        )
        values = self.load()
        self.assertEqual(
            values,
            {
                "AFD_CODEC": "wav",
                "AFD_APP": "Fire fox",
                "AFD_OUTPUT": "my out.flac",
                "AFD_BITRATE": "320k",
            },
        )
        self.assertEqual(self.warnings, [])
        self.assertTrue(path.is_file())

    def test_unknown_key_is_a_warning_and_has_no_effect(self):
        path = self.config_file("# comment\nAFD_CODEC=wav\nAFD_TYPO=1\n")
        values = self.load()
        self.assertEqual(values, {"AFD_CODEC": "wav"})
        self.assertEqual(len(self.warnings), 1)
        warning = self.warnings[0]
        self.assertIn(str(path), warning)
        self.assertIn("3", warning)
        self.assertIn("AFD_TYPO", warning)

    def test_malformed_lines_are_warnings_and_are_skipped(self):
        path = self.config_file(
            "no separator\n"
            "AFD_CODEC wav\n"
            "lower=1\n"
            "=oops\n"
            "AFD_PAD=0.5\n"
        )
        values = self.load()
        self.assertEqual(values, {"AFD_PAD": "0.5"})
        self.assertEqual(len(self.warnings), 4)
        for number, warning in enumerate(self.warnings, 1):
            with self.subTest(number=number):
                self.assertIn(str(path), warning)
                self.assertIn("%d" % number, warning)

    def test_environment_overlays_the_file(self):
        self.config_file(
            "AFD_CODEC=wav\n"
            "AFD_APP=file-app\n"
            "AFD_SINK=file-sink\n"
        )
        environ = dict(
            self.env,
            AFD_CODEC="opus",
            AFD_APP="env-app",
            AFD_CONFIG=str(self.xdg / "afd" / "config"),
            AFD_RUNTIME_DIR=str(self.root / "runtime"),
            AFD_SINK_NAME="test_sink",
        )
        values = self.load(environ)
        self.assertEqual(values["AFD_CODEC"], "opus")
        self.assertEqual(values["AFD_APP"], "env-app")
        self.assertEqual(values["AFD_SINK"], "file-sink")
        self.assertNotIn("AFD_CONFIG", values)
        self.assertNotIn("AFD_RUNTIME_DIR", values)
        self.assertNotIn("AFD_SINK_NAME", values)
        self.assertLessEqual(set(values), set(CONFIG_KEYS))

    def test_unreadable_file_warns_and_environment_still_applies(self):
        path = self.xdg / "afd" / "config"
        path.mkdir(parents=True)
        values = self.load(dict(self.env, AFD_CODEC="opus"))
        self.assertEqual(values, {"AFD_CODEC": "opus"})
        self.assertEqual(len(self.warnings), 1)
        self.assertIn(str(path), self.warnings[0])

    def test_tilde_value_is_expanded(self):
        self.config_file("AFD_OUTPUT=~/recordings/out.flac\n")
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            values = self.load()
        self.assertEqual(
            values["AFD_OUTPUT"], str(self.root / "recordings" / "out.flac")
        )

    def test_config_text_is_never_executed(self):
        marker = self.root / "executed"
        self.config_file(
            "AFD_OUTPUT=$(touch %s)\n" % marker
            + "AFD_APP=`touch %s`\n" % marker
            + "AFD_BITRATE=wrong; touch %s\n" % marker
        )
        values = self.load()
        self.assertEqual(values["AFD_OUTPUT"], "$(touch %s)" % marker)
        self.assertEqual(values["AFD_APP"], "`touch %s`" % marker)
        self.assertEqual(values["AFD_BITRATE"], "wrong; touch %s" % marker)
        self.assertFalse(marker.exists())

        args = self.parse("record")
        self.assertEqual(args.run_options.output, "$(touch %s)" % marker)
        self.assertEqual(args.run_options.tap.selectors, ("`touch %s`" % marker,))
        self.assertFalse(marker.exists())

    def test_quoted_config_values_reach_the_options(self):
        self.config_file(
            "AFD_APP='Fire fox'\n"
            'AFD_OUTPUT="out dir/mix.flac"\n'
        )
        args = self.parse("record")
        self.assertEqual(
            args.run_options.tap,
            dataclasses.replace(TapRequest(), mode="isolate", selectors=("Fire fox",)),
        )
        self.assertEqual(args.run_options.output, "out dir/mix.flac")


class BooleanTests(_ConfigTestCase):
    def test_recognized_boolean_spellings(self):
        for value in ("1", "y", "yes", "true", "on", "YES", " on "):
            with self.subTest(value=value):
                self.assertTrue(as_bool(value, "AFD_TEST"))
        for value in ("0", "n", "no", "false", "off", "OFF", " false "):
            with self.subTest(value=value):
                self.assertFalse(as_bool(value, "AFD_TEST"))

    def test_invalid_boolean_is_a_usage_error(self):
        for value in ("", "maybe", "2", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(UsageError):
                    as_bool(value, "AFD_TEST")


class PrecedenceTests(_ConfigTestCase):
    def test_cli_beats_environment_beats_file_for_values(self):
        self.config_file(
            "AFD_CODEC=wav\nAFD_BITRATE=64k\nAFD_BACKEND=pw-record\n"
        )
        options = self.parse("record").run_options
        self.assertEqual(options.post.codec, "wav")
        self.assertEqual(options.post.bitrate, "64k")
        self.assertEqual(options.backend, "pw-record")

        environ = dict(
            self.env, AFD_CODEC="opus", AFD_BITRATE="128k", AFD_BACKEND="parec"
        )
        options = self.parse("record", environ=environ).run_options
        self.assertEqual(options.post.codec, "opus")
        self.assertEqual(options.post.bitrate, "128k")
        self.assertEqual(options.backend, "parec")

        options = self.parse(
            "record",
            "--codec",
            "flac",
            "--bitrate",
            "256k",
            "--backend",
            "ffmpeg-pulse",
            environ=environ,
        ).run_options
        self.assertEqual(options.post.codec, "flac")
        self.assertEqual(options.post.bitrate, "256k")
        self.assertEqual(options.backend, "ffmpeg-pulse")

    def test_post_config_values_are_converted(self):
        self.config_file(
            "AFD_MIN_SILENCE=0.4\n"
            "AFD_PAD=0.2\n"
            "AFD_GAP=3.5\n"
            "AFD_SELECT=5.1\n"
            "AFD_BITS=24\n"
            "AFD_BITRATE=192k\n"
            "AFD_FOLD=1\n"
            "AFD_SPLIT=1\n"
            "AFD_NOTIFY=0\n"
        )
        args = self.parse("record")
        options = args.run_options.post
        self.assertEqual(options.min_silence_s, 0.4)
        self.assertEqual(options.pad_s, 0.2)
        self.assertEqual(options.split_gap_s, 3.5)
        self.assertEqual(options.select, "5.1")
        self.assertEqual(options.bits, 24)
        self.assertEqual(options.bitrate, "192k")
        self.assertTrue(options.fold)
        self.assertTrue(options.split)
        self.assertEqual(args.config["AFD_NOTIFY"], "0")
        self.assertEqual(self.warnings, [])

    def test_boolean_precedence(self):
        self.config_file(
            "AFD_NO_TRIM=0\n"
            "AFD_NO_LISTEN=1\n"
            "AFD_NO_FOLLOW=0\n"
            "AFD_SPLIT=1\n"
            "AFD_FOLD=1\n"
            "AFD_NO_MANIFEST=0\n"
        )
        file_options = self.parse("record").run_options
        self.assertTrue(file_options.post.trim)
        self.assertFalse(file_options.tap.listen)
        self.assertTrue(file_options.tap.follow)
        self.assertTrue(file_options.post.split)
        self.assertTrue(file_options.post.fold)
        self.assertTrue(file_options.post.manifest)

        environ = dict(
            self.env,
            AFD_NO_TRIM="1",
            AFD_NO_LISTEN="0",
            AFD_NO_FOLLOW="1",
            AFD_SPLIT="0",
            AFD_FOLD="0",
            AFD_NO_MANIFEST="1",
        )
        env_options = self.parse("record", environ=environ).run_options
        self.assertFalse(env_options.post.trim)
        self.assertTrue(env_options.tap.listen)
        self.assertFalse(env_options.tap.follow)
        self.assertFalse(env_options.post.split)
        self.assertFalse(env_options.post.fold)
        self.assertFalse(env_options.post.manifest)

        cli_options = self.parse(
            "record",
            "--trim",
            "--no-listen",
            "--follow",
            "--split",
            "--fold",
            "--manifest",
            environ=environ,
        ).run_options
        self.assertTrue(cli_options.post.trim)
        self.assertFalse(cli_options.tap.listen)
        self.assertTrue(cli_options.tap.follow)
        self.assertTrue(cli_options.post.split)
        self.assertTrue(cli_options.post.fold)
        self.assertTrue(cli_options.post.manifest)

    def test_target_precedence(self):
        self.config_file("AFD_APP=file-app\nAFD_SINK=file-sink\n")
        environ = dict(self.env, AFD_APP="env-app", AFD_SINK="env-sink")

        tap = self.parse("record", environ=environ).run_options.tap
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.selectors, ("env-app",))
        self.assertIsNone(tap.sink, "the sink to monitor is not where rerouted audio is played")

        listening = dict(environ, AFD_LISTEN_SINK="env-headphones")
        tap = self.parse("record", environ=listening).run_options.tap
        self.assertEqual((tap.mode, tap.sink), ("isolate", "env-headphones"))
        tap = self.parse("record", "--app", "x", "--listen-sink", "cli-headphones", environ=listening).run_options.tap
        self.assertEqual(tap.sink, "cli-headphones")
        tap = self.parse("run", "--", "mpv", environ=listening).run_options.tap
        self.assertEqual((tap.mode, tap.selectors, tap.sink), ("exec", (), "env-headphones"))
        tap = self.parse("record", "--sink", "cli-sink", environ=listening).run_options.tap
        self.assertEqual((tap.mode, tap.sink), ("monitor", "cli-sink"))

        tap = self.parse("record", "--app", "cli-app", environ=environ).run_options.tap
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.selectors, ("cli-app",))
        self.assertIsNone(tap.sink)

        tap = self.parse("record", "--sink", "cli-sink", environ=environ).run_options.tap
        self.assertEqual(tap.mode, "monitor")
        self.assertEqual(tap.sink, "cli-sink")
        self.assertEqual(tap.selectors, ())

    def test_configured_sink_selects_monitor_mode(self):
        self.config_file("AFD_SINK=file-sink\n")
        tap = self.parse("record").run_options.tap
        self.assertEqual(tap.mode, "monitor")
        self.assertEqual(tap.sink, "file-sink")

    def test_system_target_precedence(self):
        self.config_file("AFD_SYSTEM=1\n")
        self.assertEqual(self.parse("record").run_options.tap.mode, "system")

        environ = dict(self.env, AFD_SYSTEM="0")
        self.assertEqual(
            self.parse("record", environ=environ).run_options.tap.mode, "monitor"
        )

        tap = self.parse("record", "--app", "cli-app", environ=environ).run_options.tap
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.selectors, ("cli-app",))

    def test_numeric_and_layout_precedence(self):
        self.config_file(
            "AFD_RATE=44100\n"
            "AFD_WAIT=1.5\n"
            "AFD_DURATION=10\n"
            "AFD_STOP_AFTER_SILENCE=3\n"
            "AFD_LAYOUT=stereo\n"
            "AFD_THRESHOLD=-70\n"
        )
        options = self.parse("record").run_options
        self.assertEqual(options.tap.rate, 44100)
        self.assertEqual(options.tap.wait_s, 1.5)
        self.assertEqual(options.tap.layout, "stereo")
        self.assertEqual(options.duration_s, 10.0)
        self.assertEqual(options.stop_after_silence_s, 3.0)
        self.assertEqual(options.post.threshold_db, -70.0)
        self.assertEqual(options.silence_threshold_db, -70.0)

        environ = dict(
            self.env,
            AFD_RATE="48000",
            AFD_WAIT="2.5",
            AFD_DURATION="20.5",
            AFD_STOP_AFTER_SILENCE="5.5",
            AFD_LAYOUT="5.1",
            AFD_THRESHOLD="-60",
        )
        options = self.parse("record", environ=environ).run_options
        self.assertEqual(options.tap.rate, 48000)
        self.assertEqual(options.tap.wait_s, 2.5)
        self.assertEqual(options.tap.layout, "5.1")
        self.assertEqual(options.duration_s, 20.5)
        self.assertEqual(options.stop_after_silence_s, 5.5)
        self.assertEqual(options.post.threshold_db, -60.0)
        self.assertEqual(options.silence_threshold_db, -60.0)

        options = self.parse(
            "record",
            "--rate",
            "96000",
            "--wait",
            "3.5",
            "--duration",
            "30",
            "--stop-after-silence",
            "7",
            "--layout",
            "7.1",
            "--threshold",
            "-50",
            environ=environ,
        ).run_options
        self.assertEqual(options.tap.rate, 96000)
        self.assertEqual(options.tap.wait_s, 3.5)
        self.assertEqual(options.tap.layout, "7.1")
        self.assertEqual(options.duration_s, 30.0)
        self.assertEqual(options.stop_after_silence_s, 7.0)
        self.assertEqual(options.post.threshold_db, -50.0)
        self.assertEqual(options.silence_threshold_db, -50.0)

    def test_output_and_keep_master_precedence(self):
        self.config_file("AFD_OUTPUT=file.flac\nAFD_KEEP_MASTER=1\n")
        options = self.parse("record").run_options
        self.assertEqual(options.output, "file.flac")
        self.assertTrue(options.keep_master)

        environ = dict(self.env, AFD_OUTPUT="env.flac", AFD_KEEP_MASTER="0")
        options = self.parse("record", environ=environ).run_options
        self.assertEqual(options.output, "env.flac")
        self.assertFalse(options.keep_master)

        options = self.parse(
            "record", "-o", "cli.flac", "--keep-master", environ=environ
        ).run_options
        self.assertEqual(options.output, "cli.flac")
        self.assertTrue(options.keep_master)

    def test_invalid_configured_values_are_usage_errors(self):
        cases = (
            ("AFD_CODEC=bogus\n", {}),
            ("", {"AFD_BITS": "20"}),
            ("", {"AFD_RATE": "fast"}),
            ("AFD_RATE=0\n", {}),
            ("AFD_DURATION=-5\n", {}),
            ("AFD_STOP_AFTER_SILENCE=0\n", {}),
            ("", {"AFD_SPLIT": "sometimes"}),
            ("AFD_LAYOUT=surround-ish\n", {}),
            ("AFD_SYSTEM=1\nAFD_APP=x\n", {}),
        )
        for text, extra in cases:
            with self.subTest(text=text, extra=extra):
                self.config_file(text)
                environ = dict(self.env, **extra)
                with self.assertRaises(UsageError):
                    self.parse("record", environ=environ)

    def test_unknown_key_warning_reaches_parse(self):
        path = self.config_file("AFD_CODEC=wav\nAFD_NOPE=1\n")
        args = self.parse("record")
        self.assertEqual(args.run_options.post.codec, "wav")
        self.assertEqual(len(self.warnings), 1)
        self.assertIn(str(path), self.warnings[0])
        self.assertIn("AFD_NOPE", self.warnings[0])


if __name__ == "__main__":
    unittest.main()
