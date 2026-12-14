import unittest

from afd import formats


class LayoutTests(unittest.TestCase):
    def test_pulse_surround_map_becomes_ffmpeg_7_1(self):
        pulse = ("front-left", "front-right", "front-center", "lfe",
                 "rear-left", "rear-right", "side-left", "side-right")
        channels = formats.pulse_map_to_ff(pulse)
        self.assertEqual(formats.layout_name(channels), "7.1")
        self.assertEqual(formats.ff_to_pulse_map(channels), pulse)

    def test_mono_round_trips(self):
        self.assertEqual(formats.pulse_map_to_ff(("mono",)), ("FC",))
        self.assertEqual(formats.ff_to_pulse_map(("FC",)), ("mono",))

    def test_nonstandard_order_keeps_its_order_in_the_name(self):
        self.assertEqual(formats.layout_name(("FR", "FL")), "FR+FL")
        self.assertEqual(formats.layout_channels("FR+FL"), ("FR", "FL"))

    def test_aux_positions_have_no_ffmpeg_name(self):
        with self.assertRaises(ValueError):
            formats.pulse_map_to_ff(("front-left", "aux0"))

    def test_unknown_or_repeated_channels_are_rejected(self):
        for layout in ("9.9", "FL+XX", "FL+FL"):
            with self.assertRaises(ValueError):
                formats.layout_channels(layout)

    def test_ffmpeg_pulse_input_is_faithful_only_where_waveex_matches(self):
        faithful = {name for name, channels in formats.LAYOUTS.items()
                    if formats.ffmpeg_pulse_is_faithful(channels)}
        self.assertEqual(faithful, {"mono", "stereo", "5.1"})


if __name__ == "__main__":
    unittest.main()
