"""Public behavior of afd.cli.parse_args and the output-path helpers.

These tests are hermetic: every configuration lookup points at a temporary
XDG_CONFIG_HOME in the test scratch directory, and no audio server or external tool is
touched.
"""
import contextlib
import dataclasses
import datetime
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from afd import cli, runner
from afd.cli import parse_args
from afd.config import CONFIG_KEYS
from afd.contracts import (
    AfdError,
    CaptureRequest,
    Exit,
    PostOptions,
    SampleSpec,
    Stream,
    TapRequest,
    UsageError,
)
from afd.runner import RunOptions

from ..scratch import scratch_root

SCRATCH_ROOT = scratch_root("option-tests")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _field_default(cls, name):
    for item in dataclasses.fields(cls):
        if item.name != name:
            continue
        if item.default is not dataclasses.MISSING:
            return item.default
        if item.default_factory is not dataclasses.MISSING:
            return item.default_factory()
    raise AssertionError("%s has no default for %s" % (cls.__name__, name))


def _stamp(started_at):
    return datetime.datetime.fromtimestamp(started_at).strftime("%Y%m%d-%H%M%S")


def _stream(app_name="firefox", media_name="Lecture", **overrides):
    values = dict(
        index=7,
        sink_name="speakers",
        spec=SampleSpec("s16le", 48000, 2),
        channels=("FL", "FR"),
        channel_map=("front-left", "front-right"),
        app_name=app_name,
        app_binary="firefox",
        pid=1234,
        media_name=media_name,
        corked=False,
        muted=False,
        volume_percent=100.0,
        properties={},
    )
    values.update(overrides)
    return Stream(**values)


@contextlib.contextmanager
def _cwd(path):
    previous = os.getcwd()
    os.chdir(str(path))
    try:
        yield
    finally:
        os.chdir(previous)


class _CliTestCase(unittest.TestCase):
    def setUp(self):
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="args-", dir=str(SCRATCH_ROOT)))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.xdg = self.root / "xdg"
        self.xdg.mkdir()
        self.env = {"XDG_CONFIG_HOME": str(self.xdg)}
        self.warnings = []

    def parse(self, *argv, environ=None):
        mapping = dict(self.env) if environ is None else environ
        return parse_args(list(argv), environ=mapping, warn=self.warnings.append)


class DefaultTests(_CliTestCase):
    def test_capture_commands_default_to_contract_values(self):
        for command in ("record", "start", "toggle"):
            with self.subTest(command=command):
                self.warnings.clear()
                options = self.parse(command).run_options
                self.assertEqual(options.tap, TapRequest())
                self.assertEqual(options.post, PostOptions())
                self.assertEqual(options.backend, _field_default(CaptureRequest, "backend"))
                self.assertEqual(options.duration_s, _field_default(CaptureRequest, "duration_s"))
                self.assertEqual(
                    options.stop_after_silence_s,
                    _field_default(CaptureRequest, "stop_after_silence_s"),
                )
                self.assertEqual(
                    options.silence_threshold_db,
                    _field_default(CaptureRequest, "silence_threshold_db"),
                )
                self.assertEqual(options.output, _field_default(RunOptions, "output"))
                self.assertEqual(options.keep_master, _field_default(RunOptions, "keep_master"))
                self.assertEqual(self.warnings, [])

    def test_trim_defaults_to_contract_values(self):
        args = self.parse("trim", "master.wav")
        self.assertEqual(args.post_options, PostOptions())
        self.assertIsNone(args.output)
        self.assertEqual(args.command, "trim")

    def test_analyze_threshold_defaults_to_post_threshold(self):
        args = self.parse("analyze", "master.wav")
        self.assertEqual(args.threshold_db, _field_default(PostOptions, "threshold_db"))


class StrictParsingTests(_CliTestCase):
    def test_an_abbreviated_option_is_refused(self):
        for argv in (("trim", "a.wav", "--code", "flac"), ("record", "--dur", "3"), ("--js", "status"),
                     ("status", "--js")):
            with self.subTest(argv=argv), self.assertRaisesRegex(UsageError, "unrecognized arguments"):
                self.parse(*argv)

    def test_an_option_given_twice_is_refused(self):
        for argv in (("trim", "a.wav", "--codec", "wav", "--codec", "flac"),
                     ("trim", "a.wav", "-o", "x.flac", "--output=y.flac"),
                     ("record", "--sink", "a", "--sink", "b"),
                     ("trim", "a.wav", "--split", "--split"),
                     ("record", "--no-listen", "--no-listen"),
                     ("status", "--json", "--json")):
            with self.subTest(argv=argv), self.assertRaisesRegex(UsageError, "given more than once"):
                self.parse(*argv)

    def test_repeatable_options_and_the_program_of_run_are_left_alone(self):
        self.assertEqual(self.parse("trim", "a.wav", "-vv", "-v").verbose, 3)
        options = self.parse("record", "--app", "a", "--app", "b").run_options
        self.assertEqual(options.tap.selectors, ("a", "b"))
        self.assertTrue(self.parse("--json", "status", "--json").json)
        args = self.parse("run", "--codec", "wav", "--", "play", "--codec", "x", "--codec", "y")
        self.assertEqual(args.run_options.post.codec, "wav")


class TargetModeTests(_CliTestCase):
    def test_monitor_is_the_default_target(self):
        for command in ("record", "start", "toggle"):
            with self.subTest(command=command):
                self.assertEqual(self.parse(command).run_options.tap, TapRequest())

    def test_sink_selects_monitor_mode(self):
        tap = self.parse("record", "--sink", "alsa_output.speakers").run_options.tap
        self.assertEqual(tap, dataclasses.replace(TapRequest(), sink="alsa_output.speakers"))

    def test_repeatable_app_selects_isolate_mode(self):
        tap = self.parse("record", "--app", "firefox", "--app", "mpv").run_options.tap
        self.assertEqual(
            tap,
            dataclasses.replace(
                TapRequest(), mode="isolate", selectors=("firefox", "mpv")
            ),
        )

    def test_single_app_is_an_isolate_selector(self):
        tap = self.parse("record", "--app", r"^firefox$").run_options.tap
        self.assertEqual(tap.mode, "isolate")
        self.assertEqual(tap.selectors, (r"^firefox$",))

    def test_system_selects_system_mode(self):
        tap = self.parse("record", "--system").run_options.tap
        self.assertEqual(tap, dataclasses.replace(TapRequest(), mode="system"))

    def test_run_forces_exec_mode(self):
        args = self.parse("run", "--", "mpv", "track.flac")
        self.assertEqual(args.command, "run")
        self.assertEqual(
            args.run_options.tap, dataclasses.replace(TapRequest(), mode="exec")
        )
        self.assertEqual(args.run_options.tap.selectors, ())

    def test_listen_sink_names_where_rerouted_audio_stays_audible(self):
        tap = self.parse("record", "--app", "mpv", "--listen-sink", "headphones").run_options.tap
        self.assertEqual((tap.mode, tap.sink, tap.selectors), ("isolate", "headphones", ("mpv",)))

        tap = self.parse("record", "--system", "--listen-sink", "headphones").run_options.tap
        self.assertEqual((tap.mode, tap.sink), ("system", "headphones"))

        tap = self.parse("run", "--listen-sink", "headphones", "--", "mpv", "a.flac").run_options.tap
        self.assertEqual((tap.mode, tap.sink), ("exec", "headphones"))

    def test_listen_sink_is_refused_for_a_monitor_capture(self):
        for argv in (("record", "--listen-sink", "headphones"),
                     ("record", "--sink", "speakers", "--listen-sink", "headphones")):
            with self.subTest(argv=argv):
                with self.assertRaises(UsageError):
                    self.parse(*argv)

    def test_run_keeps_capture_and_post_options(self):
        args = self.parse(
            "run", "--backend", "parec", "--split", "--", "true"
        )
        self.assertEqual(args.run_options.tap.mode, "exec")
        self.assertEqual(args.run_options.backend, "parec")
        self.assertTrue(args.run_options.post.split)

    def test_target_flags_are_mutually_exclusive(self):
        for argv in (
            ("record", "--app", "firefox", "--system"),
            ("record", "--sink", "speakers", "--app", "firefox"),
            ("record", "--sink", "speakers", "--system"),
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(UsageError):
                    self.parse(*argv)


class CaptureOptionTests(_CliTestCase):
    def test_layout_accepts_standard_and_custom_names(self):
        self.assertEqual(
            self.parse("record", "--layout", "5.1").run_options.tap.layout, "5.1"
        )
        self.assertEqual(
            self.parse("record", "--layout", "FL+FR").run_options.tap.layout, "FL+FR"
        )
        with self.assertRaises(UsageError):
            self.parse("record", "--layout", "surround-ish")

    def test_rate_is_validated(self):
        self.assertEqual(
            self.parse("record", "--rate", "44100").run_options.tap.rate, 44100
        )
        for value in ("0", "-48000", "fast"):
            with self.subTest(value=value):
                with self.assertRaises(UsageError):
                    self.parse("record", "--rate", value)

    def test_listen_and_follow_defaults_and_negative_flags(self):
        defaults = self.parse("record").run_options.tap
        self.assertTrue(defaults.listen)
        self.assertTrue(defaults.follow)

        self.assertFalse(self.parse("record", "--no-listen").run_options.tap.listen)
        self.assertFalse(self.parse("record", "--no-follow").run_options.tap.follow)
        self.assertTrue(self.parse("record", "--listen").run_options.tap.listen)
        self.assertTrue(self.parse("record", "--follow").run_options.tap.follow)

    def test_wait_is_converted_and_validated(self):
        self.assertEqual(
            self.parse("record", "--wait", "2.5").run_options.tap.wait_s, 2.5
        )
        self.assertEqual(self.parse("record", "--wait", "0").run_options.tap.wait_s, 0.0)
        with self.assertRaises(UsageError):
            self.parse("record", "--wait", "-0.5")

    def test_backend_choices(self):
        self.assertEqual(
            self.parse("record").run_options.backend,
            _field_default(CaptureRequest, "backend"),
        )
        for backend in ("ffmpeg-pulse", "parec", "pw-record"):
            with self.subTest(backend=backend):
                self.assertEqual(
                    self.parse("record", "--backend", backend).run_options.backend,
                    backend,
                )
        with self.assertRaises(UsageError):
            self.parse("record", "--backend", "alsa")

    def test_duration_is_converted_and_positive(self):
        self.assertEqual(
            self.parse("record", "--duration", "12.5").run_options.duration_s, 12.5
        )
        self.assertIsNone(self.parse("record").run_options.duration_s)
        for value in ("0", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(UsageError):
                    self.parse("record", "--duration", value)

    def test_stop_after_silence_is_converted_and_positive(self):
        self.assertEqual(
            self.parse("record", "--stop-after-silence", "4.5")
            .run_options.stop_after_silence_s,
            4.5,
        )
        self.assertIsNone(
            self.parse("record").run_options.stop_after_silence_s
        )
        for value in ("0", "-2"):
            with self.subTest(value=value):
                with self.assertRaises(UsageError):
                    self.parse("record", "--stop-after-silence", value)

    def test_threshold_feeds_capture_stop_and_trimming(self):
        options = self.parse("record", "--threshold", "-42.5").run_options
        self.assertEqual(options.post.threshold_db, -42.5)
        self.assertEqual(options.silence_threshold_db, -42.5)


class PostOptionTests(_CliTestCase):
    # One sample per PostOptions field: (command line, configuration value, expected value).
    FIELD_SAMPLES = {
        "trim": (["--no-trim"], "1", False),
        "threshold_db": (["--threshold", "-35.5"], "-35.5", -35.5),
        "min_silence_s": (["--min-silence", "0.35"], "0.35", 0.35),
        "pad_s": (["--pad", "0.125"], "0.125", 0.125),
        "split": (["--split"], "yes", True),
        "split_gap_s": (["--gap", "1.5"], "1.5", 1.5),
        "codec": (["--codec", "wavpack"], "wavpack", "wavpack"),
        "bits": (["--bits", "16"], "16", 16),
        "bitrate": (["--bitrate", "192k"], "192k", "192k"),
        "select": (["--select", "5.1(side)"], "5.1(side)", "5.1(side)"),
        "fold": (["--fold"], "on", True),
        "downmix": (["--downmix", "stereo"], "stereo", "stereo"),
        "manifest": (["--no-manifest"], "true", False),
        "tags": (["--tag", "Title=a=b"], "title=a=b", (("title", "a=b"),)),
    }

    def test_every_post_field_is_reachable_from_the_command_line_and_the_configuration(self):
        fields = {item.name for item in dataclasses.fields(PostOptions)}
        self.assertEqual(
            set(self.FIELD_SAMPLES), fields,
            "a PostOptions field has no command-line mapping covered here",
        )
        self.assertEqual(set(cli.POST_FIELDS), fields)
        defaults = PostOptions()
        for name, (argv, configured, expected) in self.FIELD_SAMPLES.items():
            key = cli.POST_FIELDS[name].key
            self.assertIn(key, CONFIG_KEYS)
            self.assertNotEqual(expected, getattr(defaults, name), "sample equals the default")
            only_this = dataclasses.replace(defaults, **{name: expected})
            with self.subTest(field=name, source="record"):
                self.assertEqual(self.parse("record", *argv).run_options.post, only_this)
            with self.subTest(field=name, source="trim"):
                self.assertEqual(self.parse("trim", "master.flac", *argv).post_options, only_this)
            with self.subTest(field=name, source="configuration"):
                environ = dict(self.env)
                environ[key] = configured
                self.assertEqual(self.parse("record", environ=environ).run_options.post, only_this)
            self.assertEqual(self.warnings, [])

    def test_tags_are_named_once_and_refused_where_nothing_holds_them(self):
        tags = self.parse("record", "--tag", "title=a", "--tag", "artist=x", "--tag", "TITLE=b")
        self.assertEqual(tags.run_options.post.tags, (("title", "b"), ("artist", "x")))
        for argv in (["--tag", "title"], ["--tag", "=x"], ["--tag", "title=a", "--codec", "ac3"]):
            with self.subTest(argv=argv), self.assertRaises(UsageError):
                self.parse("record", *argv)

    def test_post_defaults_come_from_the_contract(self):
        self.assertEqual(self.parse("record").run_options.post, PostOptions())
        self.assertEqual(self.parse("trim", "master.flac").post_options, PostOptions())

    def test_post_values_are_validated(self):
        cases = (
            ("--codec", "bogus"),
            ("--bits", "20"),
            ("--bits", "fast"),
            ("--min-silence", "-0.1"),
            ("--pad", "-0.1"),
            ("--gap", "-1"),
            ("--downmix", "surround-ish"),
            ("--select", "FL+FL"),
            ("--threshold", "loud"),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                with self.assertRaises(UsageError):
                    self.parse("record", *argv)

    def test_contradictory_post_options_are_refused_before_a_capture(self):
        cases = (
            ("--fold", "--downmix", "stereo"),
            ("--select", "stereo", "--fold"),
            ("--select", "stereo", "--downmix", "mono"),
            ("--split", "--no-trim"),
            ("--gap", "0"),
        )
        for argv in cases:
            for command in (("record",), ("trim", "master.caf")):
                with self.subTest(argv=argv, command=command[0]):
                    with self.assertRaises(UsageError):
                        self.parse(*(command + argv))

    def test_trim_command_accepts_post_options_and_output(self):
        args = self.parse(
            "trim", "master.wav", "--codec", "opus", "--split", "-o", "trimmed.out"
        )
        self.assertEqual(args.post_options.codec, "opus")
        self.assertTrue(args.post_options.split)
        self.assertEqual(args.output, "trimmed.out")


class OutputOptionTests(_CliTestCase):
    def test_output_and_keep_master_defaults(self):
        options = self.parse("record").run_options
        self.assertIsNone(options.output)
        self.assertFalse(options.keep_master)

    def test_short_and_long_output_are_not_resolved_by_the_parser(self):
        self.assertEqual(
            self.parse("record", "-o", "capture.flac").run_options.output,
            "capture.flac",
        )
        self.assertEqual(
            self.parse("record", "--output", "dir/").run_options.output, "dir/"
        )

    def test_keep_master_is_a_flag(self):
        self.assertTrue(
            self.parse("record", "--keep-master").run_options.keep_master
        )

    def test_run_and_toggle_accept_output_options(self):
        self.assertEqual(
            self.parse("run", "-o", "out", "--", "true").run_options.output, "out"
        )
        self.assertEqual(
            self.parse("toggle", "-o", "out").run_options.output, "out"
        )


class OutputNamingTests(_CliTestCase):
    started_at = 1700000000.0

    def test_safe_name_produces_a_plain_filename(self):
        name = runner.safe_name('My App: "Song" / mix?')
        self.assertEqual(name, "My-App-Song-mix")
        self.assertRegex(name, SAFE_NAME)
        self.assertNotIn("/", name)
        self.assertNotIn(os.sep, name)

    def test_safe_name_never_traverses_directories(self):
        for value in ("../../etc/passwd", "..", "/", "a/../b"):
            with self.subTest(value=value):
                name = runner.safe_name(value)
                self.assertEqual(Path(name).name, name)
                self.assertNotIn("/", name)
                self.assertNotEqual(name, "..")

    def test_safe_name_falls_back_and_truncates(self):
        self.assertEqual(runner.safe_name(""), "afd")
        self.assertEqual(runner.safe_name("---"), "afd")
        name = runner.safe_name("a" * 250)
        self.assertEqual(len(name), 100)
        self.assertRegex(name, SAFE_NAME)

    def test_default_name_uses_app_media_and_start_time(self):
        path = runner.default_output_path(
            [_stream("firefox", "Lecture")], self.started_at, "flac", self.root
        )
        self.assertEqual(path.parent, self.root)
        self.assertEqual(
            path.name, "firefox-Lecture-%s.flac" % _stamp(self.started_at)
        )

    def test_default_name_deduplicates_identical_parts(self):
        path = runner.default_output_path(
            [_stream("firefox", "firefox")], self.started_at, "flac", self.root
        )
        self.assertEqual(path.name, "firefox-%s.flac" % _stamp(self.started_at))

    def test_default_name_handles_missing_parts(self):
        only_media = runner.default_output_path(
            [_stream("", "Lecture")], self.started_at, "flac", self.root
        )
        self.assertEqual(only_media.name, "Lecture-%s.flac" % _stamp(self.started_at))
        empty = runner.default_output_path([], self.started_at, "flac", self.root)
        self.assertEqual(empty.name, "afd-%s.flac" % _stamp(self.started_at))

    def test_default_name_uses_the_codec_suffix(self):
        for codec, suffix in (("flac", ".flac"), ("wav", ".wav"), ("opus", ".opus")):
            with self.subTest(codec=codec):
                path = runner.default_output_path(
                    [_stream("firefox", "Lecture")], self.started_at, codec, self.root
                )
                self.assertTrue(path.name.endswith(suffix), path.name)

    def test_default_name_without_directory_uses_cwd(self):
        with _cwd(self.root):
            path = runner.default_output_path(
                [_stream("firefox", "Lecture")], self.started_at, "flac"
            )
            self.assertEqual(path.parent, self.root)

    def test_choose_default_path_uses_cwd_and_creates_nothing(self):
        with _cwd(self.root):
            path = runner.choose_output_path(
                None, [_stream("firefox", "Lecture")], self.started_at, "flac", False
            )
            self.assertEqual(path.parent, self.root)
            self.assertEqual(
                path.name, "firefox-Lecture-%s.flac" % _stamp(self.started_at)
            )
            self.assertFalse(path.exists())

    def test_choose_fills_a_missing_suffix_from_the_codec(self):
        path = runner.choose_output_path(
            str(self.root / "mix"), [_stream()], self.started_at, "wav", False
        )
        self.assertEqual(path, Path(str(self.root / "mix.wav")))
        self.assertFalse(path.exists())

    def test_choose_keeps_an_explicit_suffix(self):
        path = runner.choose_output_path(
            str(self.root / "mix.custom"), [_stream()], self.started_at, "flac", False
        )
        self.assertEqual(path, Path(str(self.root / "mix.custom")))

    def test_choose_uses_an_existing_directory_as_the_parent(self):
        directory = self.root / "recordings"
        directory.mkdir()
        path = runner.choose_output_path(
            str(directory), [_stream("firefox", "Lecture")], self.started_at, "flac", False
        )
        self.assertEqual(path.parent, directory)
        self.assertEqual(
            path.name, "firefox-Lecture-%s.flac" % _stamp(self.started_at)
        )

    def test_choose_treats_a_trailing_separator_as_a_directory(self):
        directory = self.root / "nested"
        path = runner.choose_output_path(
            str(directory) + os.sep,
            [_stream("firefox", "Lecture")],
            self.started_at,
            "flac",
            False,
        )
        self.assertEqual(path.parent, directory)
        self.assertTrue(directory.is_dir())
        self.assertFalse(path.exists())

    def test_choose_creates_missing_parents(self):
        path = runner.choose_output_path(
            str(self.root / "a" / "b" / "mix"), [], self.started_at, "flac", False
        )
        self.assertTrue(path.parent.is_dir())
        self.assertEqual(path.name, "mix.flac")

    def test_choose_makes_a_relative_request_absolute(self):
        with _cwd(self.root):
            path = runner.choose_output_path(
                "mix", [_stream()], self.started_at, "wav", False
            )
        self.assertEqual(path, self.root / "mix.wav")
        self.assertTrue(path.is_absolute())

    def test_trim_names_output_next_to_the_input(self):
        source = self.root / "source.wav"
        source.write_bytes(b"not really audio")
        path = runner.choose_output_path(
            None, [], self.started_at, "opus", False, input_path=source
        )
        self.assertEqual(path, Path(str(self.root / "source-trimmed.opus")))

    def test_requested_output_wins_over_the_trim_input_name(self):
        source = self.root / "source.wav"
        source.write_bytes(b"not really audio")
        path = runner.choose_output_path(
            str(self.root / "chosen"), [], self.started_at, "opus", False, input_path=source
        )
        self.assertEqual(path, Path(str(self.root / "chosen.opus")))

    def test_choose_refuses_to_overwrite_an_existing_file(self):
        target = self.root / "mix.flac"
        target.write_bytes(b"existing")
        with self.assertRaises(AfdError) as caught:
            runner.choose_output_path(
                str(self.root / "mix"), [_stream()], self.started_at, "flac", False
            )
        self.assertIn(str(target), str(caught.exception))
        self.assertEqual(caught.exception.exit_code, Exit.USAGE)
        self.assertEqual(target.read_bytes(), b"existing")

    def test_split_refuses_an_existing_first_numbered_file(self):
        first = self.root / "mix-01.flac"
        first.write_bytes(b"existing")
        with self.assertRaises(AfdError) as caught:
            runner.choose_output_path(
                str(self.root / "mix"), [_stream()], self.started_at, "flac", True
            )
        self.assertIn(str(first), str(caught.exception))
        self.assertEqual(caught.exception.exit_code, Exit.USAGE)
        self.assertEqual(first.read_bytes(), b"existing")

    def test_split_returns_the_unnumbered_stem(self):
        path = runner.choose_output_path(
            str(self.root / "mix"), [_stream()], self.started_at, "flac", True
        )
        self.assertEqual(path, Path(str(self.root / "mix.flac")))
        self.assertFalse((self.root / "mix-01.flac").exists())


if __name__ == "__main__":
    unittest.main()
