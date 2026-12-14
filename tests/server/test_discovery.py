"""Consumer-visible playback stream selector behavior."""
from __future__ import annotations

import unittest

from afd.contracts import SampleSpec, Stream, TargetNotFound
from afd.server import match_streams


def stream(index: int, app: str = "", binary: str = "", media: str = "") -> Stream:
    properties = {}
    if app:
        properties["application.name"] = app
    if binary:
        properties["application.process.binary"] = binary
    if media:
        properties["media.name"] = media
    return Stream(
        index=index,
        sink_name="speakers",
        spec=SampleSpec("float32le", 48000, 2),
        channels=("FL", "FR"),
        channel_map=("front-left", "front-right"),
        app_name=app,
        app_binary=binary,
        pid=None,
        media_name=media,
        corked=False,
        muted=False,
        volume_percent=100.0,
        properties=properties,
    )


class MatchStreamsTest(unittest.TestCase):
    def test_numeric_selector_is_an_index_not_a_regex(self) -> None:
        streams = [stream(7, app="player 12"), stream(12, app="other")]
        self.assertEqual([streams[1]], match_streams(streams, "12"))
        self.assertEqual([streams[0]], match_streams(streams, "07"))

    def test_regex_searches_all_user_facing_names_case_insensitively(self) -> None:
        streams = [
            stream(1, app="Firefox"),
            stream(2, binary="MPV"),
            stream(3, media="Quartet in E-flat"),
            stream(4),
        ]
        self.assertEqual([streams[0]], match_streams(streams, "firef"))
        self.assertEqual([streams[1]], match_streams(streams, "mpv"))
        self.assertEqual([streams[2]], match_streams(streams, "e-flat"))
        self.assertEqual([], match_streams(streams, "absent"))

    def test_invalid_regex_has_an_actionable_target_error(self) -> None:
        with self.assertRaisesRegex(TargetNotFound, "invalid stream selector"):
            match_streams([stream(1, app="player")], "[unterminated")


if __name__ == "__main__":
    unittest.main()
