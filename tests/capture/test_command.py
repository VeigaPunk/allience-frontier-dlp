from __future__ import annotations

import unittest

from afd.capture import _toolchain
from afd.capture._command import build_plan
from afd.capture._recorder import select_backend
from afd.capture._toolchain import Inspection
from afd.contracts import CaptureFailed, MissingDependency, SampleSpec, Toolchain
from afd.formats import SAMPLE_FORMATS

from . import support
from .support import long_option, option

ALL_BACKENDS = ("ffmpeg-pulse", "parec", "pw-record")
MONO = ("FC",)
STEREO = ("FL", "FR")
SURROUND_3_1 = ("FL", "FR", "FC", "LFE")
QUAD = ("FL", "FR", "BL", "BR")
SURROUND_5_1 = ("FL", "FR", "FC", "LFE", "BL", "BR")
SURROUND_5_1_SIDE = ("FL", "FR", "FC", "LFE", "SL", "SR")
SURROUND_7_1 = ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR")
SURROUND_7_1_WIDE = ("FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC")
SURROUND_7_1_4 = SURROUND_7_1 + ("TFL", "TFR", "TBL", "TBR")
FFMPEG = "/opt/afd/ffmpeg"


def spec(channels, fmt="float32le", rate=48000):
    return SampleSpec(fmt, rate, len(channels))


def plan(backend, channels=STEREO, fmt="float32le", rate=48000, source="afd_sink.monitor", **more):
    producer = {"parec": "/opt/afd/parec", "pw-record": "/opt/afd/pw-record"}.get(backend)
    return build_plan(
        backend, FFMPEG, source, spec(channels, fmt, rate), channels,
        producer_executable=producer, **more
    )


def inspection(backends=ALL_BACKENDS):
    toolchain = Toolchain(FFMPEG, "6.1.1", "ffprobe", "ffmpeg-pulse" in backends, tuple(backends))
    producers = {name: "/opt/afd/" + name for name in backends if name != "ffmpeg-pulse"}
    return Inspection(toolchain, FFMPEG, producers)


class RecorderArgvTests(unittest.TestCase):
    def test_pulse_input_forces_the_sample_format_before_opening_the_device(self):
        for name, sample in SAMPLE_FORMATS.items():
            if name == "s24-32le":
                continue                      # captured as s32le, see record()
            with self.subTest(format=name):
                argv = plan("ffmpeg-pulse", SURROUND_5_1, fmt=name, rate=44100).recorder
                device = argv.index("pulse")
                self.assertEqual(argv[device - 1], "-f")
                # An input option only applies when it precedes -i; without the codec the
                # device records signed 16-bit.
                self.assertLess(argv.index("-c:a"), device)
                self.assertEqual(option(argv, "-c:a"), sample.codec)
                self.assertLess(device, argv.index("-i"))
                self.assertEqual(option(argv, "-i"), "afd_sink.monitor")
                self.assertEqual(option(argv, "-sample_rate"), "44100")
                self.assertEqual(option(argv, "-channels"), "6")
                self.assertEqual(option(argv, "-wallclock"), "0")

    def test_inputs_start_without_stream_analysis(self):
        # Analysis holds the first seconds of a live input back: 2.5 s on the pulse device,
        # and on FFmpeg 4 and 5 everything a pipe delivers until it has seen enough.
        for backend in ALL_BACKENDS:
            with self.subTest(backend=backend):
                argv = plan(backend).recorder
                head = argv[:argv.index("-i")]
                self.assertEqual(option(head, "-probesize"), "32")
                self.assertEqual(option(head, "-analyzeduration"), "0")
                self.assertEqual(option(head, "-guess_layout_max"), "0")

    def test_pulse_fragment_is_fifty_milliseconds_of_whole_frames(self):
        cases = (
            (STEREO, "float32le", 48000, 2 * 4 * 2400),
            (SURROUND_7_1, "float32le", 48000, 8 * 4 * 2400),
            (SURROUND_5_1, "s24le", 44100, 6 * 3 * 2205),
            (STEREO, "s16le", 96000, 2 * 2 * 4800),
            (MONO, "u8", 8000, 400),
        )
        for channels, fmt, rate, expected in cases:
            with self.subTest(channels=channels, fmt=fmt, rate=rate):
                argv = plan("ffmpeg-pulse", channels, fmt=fmt, rate=rate).recorder
                self.assertEqual(option(argv, "-fragment_size"), str(expected))

    def test_raw_input_names_format_rate_and_channel_count_only(self):
        raw_formats = {"u8": "u8", "s16le": "s16le", "s24le": "s24le", "s32le": "s32le",
                       "float32le": "f32le"}
        for name, raw_format in raw_formats.items():
            for backend in ("parec", "pw-record"):
                if (backend, name) == ("pw-record", "s24le"):
                    continue
                with self.subTest(format=name, backend=backend):
                    argv = plan(backend, SURROUND_7_1_4, fmt=name, rate=96000).recorder
                    source = argv.index("pipe:0")
                    self.assertEqual(argv[source - 1], "-i")
                    head = argv[:source]
                    self.assertEqual(option(head, "-f"), raw_format)
                    self.assertEqual(option(head, "-ar"), "96000")
                    self.assertEqual(option(head, "-ac"), "12")
                    # Layout spellings differ between FFmpeg generations and none can say
                    # 7.1.4 everywhere; the pipeline must not depend on any of them.
                    for generation_specific in ("-ch_layout", "-channel_layout", "-channels"):
                        self.assertNotIn(generation_specific, argv)
                    self.assertIn("-nostdin", argv)

    def test_duration_limits_the_input_not_the_output(self):
        for backend in ALL_BACKENDS:
            with self.subTest(backend=backend):
                argv = plan(backend, duration_s=0.3).recorder
                self.assertAlmostEqual(float(option(argv, "-t")), 0.3)
                self.assertLess(argv.index("-t"), argv.index("-i"))
                self.assertNotIn("-t", plan(backend).recorder)

    def test_master_branch_is_raw_pcm_in_the_captured_format_on_stdout(self):
        master_formats = {"u8": ("pcm_s8", "s8"), "s16le": ("pcm_s16le", "s16le"),
                          "s24le": ("pcm_s24le", "s24le"), "s32le": ("pcm_s32le", "s32le"),
                          "float32le": ("pcm_f32le", "f32le")}
        for name, (codec, raw_format) in master_formats.items():
            with self.subTest(format=name):
                argv = plan("parec", SURROUND_5_1, fmt=name).recorder
                output = argv[argv.index("-filter_complex"):]
                target = output.index("pipe:1")
                master = output[output.index("[afd_master]"):target]
                self.assertEqual(option(master, "-c:a"), codec)
                self.assertEqual(option(master, "-f"), raw_format)
                self.assertEqual(option(master, "-flush_packets"), "1")
                # Nothing may resample, remix or reformat on the way to the master.
                for converting in ("-ar", "-ac", "-af", "-sample_fmt", "-async"):
                    self.assertNotIn(converting, output)

    def test_meter_reads_a_split_branch_that_ends_in_the_null_muxer(self):
        argv = plan("ffmpeg-pulse", rate=44100).recorder
        graph = option(argv, "-filter_complex")
        self.assertTrue(graph.startswith("[0:a]asplit=2[afd_master][afd_meter];[afd_meter]"))
        self.assertIn("asetnsamples=n=4410:pad=0", graph)
        self.assertIn("measure_overall=Peak_level+Number_of_samples", graph)
        self.assertTrue(graph.endswith("[afd_meter_out]"))
        self.assertNotIn("afd_master", graph.split(";", 1)[1])
        self.assertEqual(
            [argv[index + 1] for index, arg in enumerate(argv) if arg == "-map"],
            ["[afd_master]", "[afd_meter_out]"],
        )
        self.assertEqual(argv[-3:], ("-f", "null", "-"))


class ProducerArgvTests(unittest.TestCase):
    def test_parec_requests_format_rate_and_channels_by_name(self):
        result = plan("parec", SURROUND_5_1_SIDE, fmt="s24le", rate=44100)
        argv = result.producer
        self.assertEqual(argv[0], "/opt/afd/parec")
        self.assertEqual(long_option(argv, "--device"), "afd_sink.monitor")
        self.assertEqual(long_option(argv, "--format"), "s24le")
        self.assertEqual(long_option(argv, "--rate"), "44100")
        self.assertEqual(long_option(argv, "--channels"), "6")
        self.assertEqual(
            long_option(argv, "--channel-map"),
            "front-left,front-right,front-center,lfe,side-left,side-right",
        )
        self.assertEqual(long_option(argv, "--volume"), "65536")
        self.assertIn("--raw", argv)
        self.assertIn("--no-remix", argv)
        # --no-remap would hand channels over by index and mislabel a source whose order
        # differs from the master's.
        self.assertNotIn("--no-remap", argv)
        self.assertEqual(result.display_command, argv + ("|",) + result.recorder)

    def test_parec_maps_mono_and_height_channels(self):
        self.assertEqual(long_option(plan("parec", MONO).producer, "--channel-map"), "mono")
        self.assertEqual(
            long_option(plan("parec", SURROUND_7_1_4).producer, "--channel-map"),
            "front-left,front-right,front-center,lfe,rear-left,rear-right,side-left,side-right,"
            "top-front-left,top-front-right,top-rear-left,top-rear-right",
        )

    def test_pw_record_uses_pipewire_names_and_writes_raw_pcm_to_stdout(self):
        argv = plan("pw-record", SURROUND_7_1_4, fmt="s32le", rate=96000).producer
        self.assertEqual(argv[0], "/opt/afd/pw-record")
        self.assertEqual(option(argv, "--format"), "s32")
        self.assertEqual(option(argv, "--rate"), "96000")
        self.assertEqual(option(argv, "--channels"), "12")
        self.assertEqual(option(argv, "--channel-map"), "FL,FR,FC,LFE,RL,RR,SL,SR,TFL,TFR,TRL,TRR")
        self.assertEqual(argv[-2:], ("--raw", "-"))
        formats = {"u8": "u8", "s16le": "s16", "s32le": "s32", "float32le": "f32"}
        for name, pipewire in formats.items():
            with self.subTest(format=name):
                mono = plan("pw-record", MONO, fmt=name).producer
                self.assertEqual(option(mono, "--format"), pipewire)
                self.assertEqual(option(mono, "--channel-map"), "MONO")

    def test_pw_record_addresses_a_monitor_through_its_sink(self):
        argv = plan("pw-record", source="afd_sink.monitor").producer
        self.assertEqual(option(argv, "--target"), "afd_sink")
        self.assertIn("stream.capture.sink=true", option(argv, "--properties"))
        argv = plan("pw-record", source="alsa_input.usb").producer
        self.assertEqual(option(argv, "--target"), "alsa_input.usb")
        self.assertNotIn("stream.capture.sink", option(argv, "--properties"))

    def test_pw_record_disables_every_conversion(self):
        properties = option(plan("pw-record").producer, "--properties")
        for needed in ("resample.disable=true", "channelmix.disable=true",
                       "node.dont-reconnect=true", "node.dont-fallback=true",
                       "state.restore-props=false"):
            self.assertIn(needed, properties)

    def test_libpulse_clients_are_told_not_to_follow_another_source(self):
        for backend in ("ffmpeg-pulse", "parec"):
            with self.subTest(backend=backend):
                properties = plan(backend).environment["PULSE_PROP"].split()
                self.assertIn("node.dont-reconnect=true", properties)
                self.assertIn("node.dont-fallback=true", properties)
                self.assertIn("state.restore-props=false", properties)
        inherited = plan("parec", inherited_pulse_properties="media.role=production")
        self.assertEqual(inherited.environment["PULSE_PROP"].split()[0], "media.role=production")
        self.assertIn("node.dont-reconnect=true", inherited.environment["PULSE_PROP"].split())

    def test_unknown_backend_or_missing_producer_is_rejected(self):
        with self.assertRaises(ValueError):
            build_plan("parec", FFMPEG, "afd_sink.monitor", spec(STEREO), STEREO)
        with self.assertRaises(ValueError):
            build_plan("alsa", FFMPEG, "afd_sink.monitor", spec(STEREO), STEREO,
                       producer_executable="/opt/afd/alsa")


class BackendSelectionTests(unittest.TestCase):
    def choose(self, channels, backend="auto", fmt="float32le", backends=ALL_BACKENDS):
        return select_backend(backend, spec(channels, fmt), channels, inspection(backends))

    def test_auto_takes_the_pulse_device_only_for_maps_libpulse_gives_it(self):
        support.fake_libpulse(self)           # the table of libpulse before 17
        cases = (
            (MONO, "ffmpeg-pulse"),
            (STEREO, "ffmpeg-pulse"),
            (SURROUND_3_1, "ffmpeg-pulse"),
            (QUAD, "parec"),
            (SURROUND_5_1, "ffmpeg-pulse"),
            (SURROUND_5_1_SIDE, "parec"),
            (SURROUND_7_1, "parec"),
            (SURROUND_7_1_WIDE, "ffmpeg-pulse"),
            (("FL", "FR", "FC", "BL", "BR"), "parec"),       # five channels are padded with aux
        )
        for channels, expected in cases:
            with self.subTest(channels=channels):
                self.assertEqual(self.choose(channels), expected)

    def test_eight_channels_follow_the_installed_libpulse(self):
        support.fake_libpulse(
            self, lambda count: support.LIBPULSE_17_EIGHT if count == 8 else None
        )
        self.assertEqual(self.choose(SURROUND_7_1), "ffmpeg-pulse")
        self.assertEqual(self.choose(SURROUND_7_1_WIDE), "parec")
        self.assertEqual(self.choose(SURROUND_7_1, backend="ffmpeg-pulse"), "ffmpeg-pulse")
        with self.assertRaises(CaptureFailed):
            self.choose(SURROUND_7_1_WIDE, backend="ffmpeg-pulse")

    def test_without_libpulse_only_the_stable_maps_are_trusted(self):
        support.fake_libpulse(self, lambda count: None)
        self.assertEqual(self.choose(STEREO), "ffmpeg-pulse")
        self.assertEqual(self.choose(SURROUND_5_1), "ffmpeg-pulse")
        # Which eight-channel map libpulse hands out depends on its version.
        self.assertEqual(self.choose(SURROUND_7_1), "parec")
        self.assertEqual(self.choose(SURROUND_7_1_WIDE), "parec")

    def test_auto_follows_the_installed_order(self):
        support.fake_libpulse(self)
        self.assertEqual(self.choose(STEREO, backends=("parec", "pw-record")), "parec")
        self.assertEqual(self.choose(SURROUND_7_1, backends=("pw-record",)), "pw-record")
        self.assertEqual(self.choose(SURROUND_5_1, backends=("ffmpeg-pulse",)), "ffmpeg-pulse")

    def test_auto_skips_pw_record_for_packed_24_bit(self):
        support.fake_libpulse(self)
        self.assertEqual(
            self.choose(SURROUND_5_1_SIDE, fmt="s24le", backends=("pw-record", "parec")), "parec"
        )
        with self.assertRaises(MissingDependency):
            self.choose(SURROUND_5_1_SIDE, fmt="s24le", backends=("pw-record",))
        with self.assertRaises(CaptureFailed) as caught:
            self.choose(STEREO, backend="pw-record", fmt="s24le")
        self.assertIn("packed 24-bit", str(caught.exception))

    def test_auto_fails_when_no_installed_backend_is_faithful(self):
        support.fake_libpulse(self)
        with self.assertRaises(MissingDependency) as caught:
            self.choose(SURROUND_5_1_SIDE, backends=("ffmpeg-pulse",))
        message = str(caught.exception)
        self.assertIn("5.1(side)", message)
        self.assertIn("parec", message)
        with self.assertRaises(MissingDependency) as caught:
            self.choose(STEREO, backends=())
        self.assertIn("no capture backend is installed", str(caught.exception))

    def test_forced_unfaithful_pulse_device_is_refused_with_the_reason(self):
        support.fake_libpulse(self)
        with self.assertRaises(CaptureFailed) as caught:
            self.choose(SURROUND_5_1_SIDE, backend="ffmpeg-pulse")
        message = str(caught.exception)
        self.assertIn("rear-left,rear-right", message)        # what the device would get
        self.assertIn("side-left,side-right", message)        # what was asked for
        self.assertIn("parec", message)

    def test_forced_backend_must_be_installed(self):
        support.fake_libpulse(self)
        with self.assertRaises(MissingDependency) as caught:
            self.choose(STEREO, backend="pw-record", backends=("ffmpeg-pulse",))
        self.assertIn("pw-record", str(caught.exception))
        self.assertEqual(self.choose(SURROUND_7_1, backend="parec"), "parec")


class LibpulseMapTests(unittest.TestCase):
    def test_the_installed_libpulse_is_asked_for_its_default_maps(self):
        if _toolchain.pulse_default_map(2) is None:
            self.skipTest("libpulse is not installed")
        self.assertEqual(_toolchain.pulse_default_map(1), ("mono",))
        self.assertEqual(_toolchain.pulse_default_map(2), ("front-left", "front-right"))
        self.assertEqual(
            _toolchain.pulse_default_map(6),
            ("front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right"),
        )
        eight = _toolchain.pulse_default_map(8)
        self.assertEqual(len(eight), 8)
        self.assertIn(eight[6:], (("side-left", "side-right"),
                                  ("front-left-of-center", "front-right-of-center")))
        # Counts without a default map are padded with aux positions, never truncated.
        self.assertEqual(len(_toolchain.pulse_default_map(5)), 5)
        self.assertIsNone(_toolchain.pulse_default_map(0))
        self.assertIsNone(_toolchain.pulse_default_map(33))


if __name__ == "__main__":
    unittest.main()
