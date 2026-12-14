from __future__ import annotations

import struct
import unittest

from afd.capture import _caf

from . import support

SURROUND_7_1 = ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR")


class HeaderTests(unittest.TestCase):
    def write(self, sample_format, rate, channels, payload=b""):
        path = support.scratch_dir(self) / "master.caf"
        path.write_bytes(_caf.header(sample_format, rate, channels) + payload)
        return path

    def test_native_order_is_declared_as_a_channel_bitmap(self):
        cases = {
            ("FC",): 0x4,
            ("FL", "FR"): 0x3,
            ("FL", "FR", "FC", "LFE", "BL", "BR"): 0x3F,
            ("FL", "FR", "FC", "LFE", "SL", "SR"): 0x60F,
            SURROUND_7_1: 0x63F,
            ("FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"): 0xFF,
            ("FL", "FR", "FC", "LFE", "SL", "SR", "TFL", "TFR"): 0x560F,
        }
        for channels, bitmap in cases.items():
            with self.subTest(channels=channels):
                caf = support.Caf(self.write("float32le", 48000, channels))
                self.assertEqual(caf.layout_tag, 0x10000)
                self.assertEqual(caf.bitmap, bitmap)
                self.assertEqual(caf.labels, [])
                self.assertEqual(caf.channels(), channels)
                self.assertEqual(caf.channel_count, len(channels))

    def test_any_other_order_is_declared_channel_by_channel(self):
        channels = ("FL", "FR", "BL", "BR", "FC", "LFE")
        caf = support.Caf(self.write("s16le", 44100, channels))
        self.assertEqual((caf.layout_tag, caf.bitmap), (0, 0))
        self.assertEqual(caf.labels, [1, 2, 5, 6, 3, 4])
        self.assertEqual(caf.chan_size, 12 + 20 * 6)
        self.assertEqual(caf.channels(), channels)

    def test_sample_formats_are_described_as_stored(self):
        expected = {
            # format: (CAF flags: 1 float, 2 little-endian; bytes per sample)
            "u8": (2, 1),
            "s16le": (2, 2),
            "s24le": (2, 3),
            "s32le": (2, 4),
            "s24-32le": (2, 4),
            "float32le": (3, 4),
        }
        for sample_format, (flags, width) in expected.items():
            with self.subTest(format=sample_format):
                caf = support.Caf(self.write(sample_format, 96000, ("FL", "FR", "FC")))
                self.assertEqual(caf.format_id, b"lpcm")
                self.assertEqual(caf.rate, 96000.0)
                self.assertEqual(caf.flags, flags)
                self.assertEqual(caf.bits, 8 * width)
                self.assertEqual(caf.bytes_per_frame, 3 * width)
                self.assertEqual(caf.frames_per_packet, 1)
                self.assertEqual(_caf.sample_bytes(sample_format), width)

    def test_the_data_chunk_is_last_and_open_ended_until_finalized(self):
        frame = struct.pack("<2f", 0.25, -0.25)
        path = self.write("float32le", 48000, ("FL", "FR"), frame * 100)
        caf = support.Caf(path)
        self.assertEqual(caf.order, ["desc", "chan", "data"])
        self.assertEqual(caf.data_size, -1)
        self.assertEqual(caf.edit_count, 0)
        self.assertEqual(caf.samples, frame * 100)

        self.assertEqual(_caf.finalize(path), 100)
        caf = support.Caf(path)
        self.assertEqual(caf.data_size, 4 + 800)
        self.assertEqual(caf.samples, frame * 100)

    def test_finalize_cuts_a_partial_last_frame(self):
        frame = bytes(range(1, 19))                      # 6 channels of 24-bit samples
        path = self.write("s24le", 48000, ("FL", "FR", "FC", "LFE", "BL", "BR"), frame * 7 + b"\x55" * 11)
        self.assertEqual(_caf.finalize(path), 7)
        caf = support.Caf(path)
        self.assertEqual(caf.samples, frame * 7)
        self.assertEqual(caf.data_size, 4 + 7 * 18)
        self.assertEqual(_caf.finalize(path), 7)

    def test_finalize_of_an_empty_master(self):
        path = self.write("float32le", 48000, SURROUND_7_1)
        self.assertEqual(_caf.finalize(path), 0)
        self.assertEqual(support.Caf(path).data_size, 4)

    def test_finalize_rejects_a_file_that_is_not_a_master(self):
        path = support.scratch_dir(self) / "other.caf"
        path.write_bytes(b"RIFF" + b"\0" * 64)
        with self.assertRaises(ValueError):
            _caf.finalize(path)


class NativeOrderTests(unittest.TestCase):
    def test_source_orders_are_sorted_into_ffmpeg_order(self):
        self.assertEqual(
            _caf.native_order(("FL", "FR", "BL", "BR", "FC", "LFE", "SL", "SR")), SURROUND_7_1
        )
        self.assertEqual(_caf.native_order(("FR", "FL")), ("FL", "FR"))
        self.assertEqual(_caf.native_order(("FC",)), ("FC",))
        self.assertEqual(
            _caf.native_order(("TBR", "TBL", "TFR", "TFL", "SR", "SL", "LFE", "FC", "FR", "FL")),
            ("FL", "FR", "FC", "LFE", "SL", "SR", "TFL", "TFR", "TBL", "TBR"),
        )

    def test_unknown_channel_names_are_rejected(self):
        with self.assertRaises(ValueError):
            _caf.native_order(("FL", "AUX0"))


if __name__ == "__main__":
    unittest.main()
