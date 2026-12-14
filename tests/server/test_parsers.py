import unittest
from pathlib import Path

from afd.contracts import SampleSpec
from afd.server import parsers

FIXTURES = Path(__file__).resolve().parent / "fixtures"

DEFAULT_SINK = "alsa_output.pci-0000_01_00.1.hdmi-stereo"
SURROUND_MAP = (
    "front-left",
    "front-right",
    "front-center",
    "lfe",
    "rear-left",
    "rear-right",
    "side-left",
    "side-right",
)
SURROUND_CHANNELS = ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR")


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


AUX_SINK_JSON = """[
  {
    "index": 9,
    "name": "afd_t_aux_sink",
    "description": "虚拟 7.1 at 48 kHz",
    "sample_specification": "s16le 3ch 48000Hz",
    "channel_map": "front-left,front-right,aux0",
    "monitor_source": "afd_t_aux_sink.monitor",
    "state": "IDLE",
    "properties": {
      "device.description": "虚拟声卡",
      "test.quoted": "say \\"hi\\" \\\\ now"
    }
  }
]"""

AUX_SINK_TEXT = """Sink #9
\tState: IDLE
\tName: afd_t_aux_sink
\tDescription: 虚拟 7.1 at 48 kHz
\tSample Specification: s16le 3ch 48000Hz
\tChannel Map: front-left,front-right,aux0
\tMonitor Source: afd_t_aux_sink.monitor
\tProperties:
\t\tdevice.description = "虚拟声卡"
\t\ttest.quoted = "say \\"hi\\" \\ now"
\tPorts:
\t\thdmi-output-0: HDMI / DisplayPort (type: HDMI, priority: 5900, available)
\tActive Port: hdmi-output-0
"""


class InfoParserTests(unittest.TestCase):
    def test_recorded_json_and_text_normalise_to_the_same_values(self):
        expected = {
            "default_sink": DEFAULT_SINK,
            "server_name": "PulseAudio (on PipeWire 1.6.9)",
            "default_rate": "48000",
        }
        self.assertEqual(parsers.parse_info_json(fixture("info.json")), expected)
        self.assertEqual(parsers.parse_info_text(fixture("info.txt")), expected)

    def test_missing_fields_are_empty_strings(self):
        expected = {"default_sink": "", "server_name": "", "default_rate": ""}
        self.assertEqual(parsers.parse_info_json("{}"), expected)
        self.assertEqual(parsers.parse_info_json(""), expected)
        self.assertEqual(parsers.parse_info_text("Host Name: plazir27\n"), expected)


class RecordedSinkParserTests(unittest.TestCase):
    def setUp(self):
        self.json_sinks = parsers.parse_sinks_json(fixture("sinks.json"), DEFAULT_SINK)
        self.text_sinks = parsers.parse_sinks_text(fixture("sinks.txt"), DEFAULT_SINK)

    def test_json_and_text_produce_the_same_sink_objects(self):
        self.assertEqual(len(self.json_sinks), 4)
        self.assertEqual(self.json_sinks, self.text_sinks)

    def test_default_sink_is_marked_by_name(self):
        self.assertEqual([sink.index for sink in self.json_sinks if sink.is_default], [52])
        self.assertEqual(self.json_sinks[0].name, DEFAULT_SINK)

    def test_stereo_sink_fields(self):
        sink = self.json_sinks[0]
        self.assertEqual(sink.index, 52)
        self.assertEqual(sink.spec, SampleSpec(format="s32le", rate=48000, channels=2))
        self.assertEqual(sink.channels, ("FL", "FR"))
        self.assertEqual(sink.channel_map, ("front-left", "front-right"))
        self.assertEqual(sink.monitor_source, DEFAULT_SINK + ".monitor")
        self.assertEqual(sink.state, "SUSPENDED")

    def test_eight_channel_sink_keeps_pulse_map_order_and_ffmpeg_names(self):
        sink = self.text_sinks[2]
        self.assertEqual(sink.spec, SampleSpec(format="s32le", rate=48000, channels=8))
        self.assertEqual(sink.channel_map, SURROUND_MAP)
        self.assertEqual(sink.channels, SURROUND_CHANNELS)
        self.assertFalse(sink.is_default)

    def test_escaped_property_quotes_decode_identically_in_both_formats(self):
        self.assertEqual(self.json_sinks[0].properties["iec958.codecs"], '["PCM"]')
        self.assertEqual(self.text_sinks[0].properties["iec958.codecs"], '["PCM"]')

    def test_text_properties_stop_at_the_ports_section(self):
        text_properties = self.text_sinks[0].properties
        json_properties = self.json_sinks[0].properties
        self.assertEqual(len(text_properties), len(json_properties))
        for unexpected in ("Ports", "Active Port", "Formats"):
            self.assertNotIn(unexpected, text_properties)

    def test_sink_parser_ignores_sink_inputs(self):
        self.assertEqual(parsers.parse_sinks_text(fixture("streams-synthetic.txt"), ""), ())


class SyntheticSinkParserTests(unittest.TestCase):
    def test_aux_channel_map_keeps_pulse_names_and_has_no_ffmpeg_channels(self):
        json_sinks = parsers.parse_sinks_json(AUX_SINK_JSON, "afd_t_aux_sink")
        text_sinks = parsers.parse_sinks_text(AUX_SINK_TEXT, "afd_t_aux_sink")
        self.assertEqual(json_sinks, text_sinks)
        self.assertEqual(len(json_sinks), 1)

        sink = json_sinks[0]
        self.assertEqual(sink.index, 9)
        self.assertEqual(sink.description, "虚拟 7.1 at 48 kHz")
        self.assertEqual(sink.channel_map, ("front-left", "front-right", "aux0"))
        self.assertEqual(sink.channels, ())
        self.assertEqual(sink.spec, SampleSpec(format="s16le", rate=48000, channels=3))
        self.assertTrue(sink.is_default)
        self.assertEqual(sink.properties["device.description"], "虚拟声卡")
        self.assertEqual(sink.properties["test.quoted"], 'say "hi" \\ now')


class StreamParserTests(unittest.TestCase):
    def setUp(self):
        self.json_streams = parsers.parse_streams_json(fixture("streams-synthetic.json"))
        self.text_streams = parsers.parse_streams_text(fixture("streams-synthetic.txt"))

    def test_json_and_text_produce_the_same_stream_objects(self):
        self.assertEqual(len(self.json_streams), 3)
        self.assertEqual(self.json_streams, self.text_streams)

    def test_app_media_pid_flags_and_volume(self):
        stream = self.json_streams[0]
        self.assertEqual(stream.index, 617)
        self.assertEqual(stream.app_name, "再生アプリ — 测试")
        self.assertEqual(stream.app_binary, "probe-bin")
        self.assertEqual(stream.pid, 324178)
        self.assertFalse(stream.corked)
        self.assertTrue(stream.muted)
        self.assertEqual(stream.volume_percent, 100.0)
        self.assertEqual(stream.spec, SampleSpec(format="s16le", rate=48000, channels=2))
        self.assertEqual(stream.channels, ("FL", "FR"))

    def test_property_values_survive_quotes_backslashes_and_newlines(self):
        stream = self.json_streams[0]
        self.assertEqual(
            stream.media_name,
            '第一行 "quoted" and C:\\temp\\file\n第二行 \\ end',
        )
        self.assertEqual(stream.properties["test.bsquote"], 'left \\" right')
        self.assertEqual(stream.properties["test.trailing"], "ends\\")
        self.assertEqual(stream.properties["test.empty"], "")
        self.assertEqual(stream.properties["test.equals"], "a=b=c")
        self.assertEqual(stream.properties["test.c-style"], "C:\\new\\table")
        self.assertEqual(stream.properties["test.escaped-newline"], "line1\nline2")
        self.assertEqual(stream.properties["test.tab"], "a\tb")
        self.assertEqual(
            stream.properties["test.multiline"],
            'first\n\t\tapplication.name = "not a key"\nlast',
        )
        self.assertNotIn("object.path", stream.properties)

    def test_missing_names_pid_and_volume_become_empty_or_none(self):
        stream = self.json_streams[1]
        self.assertEqual(stream.app_name, "")
        self.assertEqual(stream.app_binary, "aux-player")
        self.assertEqual(stream.media_name, "")
        self.assertIsNone(stream.pid)
        self.assertIsNone(stream.volume_percent)
        self.assertTrue(stream.corked)
        self.assertFalse(stream.muted)

    def test_aux_positions_keep_the_full_channel_map(self):
        stream = self.text_streams[1]
        self.assertEqual(stream.channel_map, ("front-left", "front-right", "aux0"))
        self.assertEqual(stream.channels, ())
        self.assertEqual(stream.spec, SampleSpec(format="s32le", rate=48000, channels=3))

    def test_mono_stream_and_sink_reference(self):
        streaming = self.json_streams[2]
        self.assertEqual(streaming.sink_name, DEFAULT_SINK)
        self.assertEqual(streaming.spec, SampleSpec(format="float32le", rate=44100, channels=1))
        self.assertEqual(streaming.channel_map, ("mono",))
        self.assertEqual(streaming.channels, ("FC",))
        self.assertEqual(streaming.volume_percent, 65.0)
        self.assertIsNone(streaming.pid)

    def test_numeric_sink_reference_is_kept_as_text(self):
        self.assertEqual(self.json_streams[0].sink_name, "611")
        self.assertEqual(self.text_streams[0].sink_name, "611")
        self.assertEqual(self.json_streams[1].sink_name, "52")

    def test_stream_parser_ignores_sinks(self):
        self.assertEqual(parsers.parse_streams_text(fixture("sinks.txt")), ())


class EmptyOutputTests(unittest.TestCase):
    def test_no_sinks_or_streams(self):
        self.assertEqual(parsers.parse_sinks_json("[]", DEFAULT_SINK), ())
        self.assertEqual(parsers.parse_sinks_text("", DEFAULT_SINK), ())
        self.assertEqual(parsers.parse_streams_json("[]"), ())
        self.assertEqual(parsers.parse_streams_text(""), ())


if __name__ == "__main__":
    unittest.main()
