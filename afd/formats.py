"""Channel positions, channel layouts and sample formats shared by every afd package.

PulseAudio and PipeWire name channel positions ("front-left"); ffmpeg names channels ("FL")
and layouts ("5.1"). Inside afd everything speaks ffmpeg channel names, in stream order.
Pulse names appear only at the audio-server boundary.
"""
from __future__ import annotations

from typing import Dict, NamedTuple, Optional, Sequence, Tuple

PULSE_TO_FF: Dict[str, str] = {
    "mono": "FC",
    "front-left": "FL",
    "front-right": "FR",
    "front-center": "FC",
    "lfe": "LFE",
    "rear-left": "BL",
    "rear-right": "BR",
    "rear-center": "BC",
    "side-left": "SL",
    "side-right": "SR",
    "front-left-of-center": "FLC",
    "front-right-of-center": "FRC",
    "top-center": "TC",
    "top-front-left": "TFL",
    "top-front-center": "TFC",
    "top-front-right": "TFR",
    "top-rear-left": "TBL",
    "top-rear-center": "TBC",
    "top-rear-right": "TBR",
}
FF_TO_PULSE: Dict[str, str] = {ff: pulse for pulse, ff in PULSE_TO_FF.items() if pulse != "mono"}

# Standard ffmpeg layouts, channels in ffmpeg's native order.
LAYOUTS: Dict[str, Tuple[str, ...]] = {
    name: tuple(spec.split("+"))
    for name, spec in (
        ("mono", "FC"),
        ("stereo", "FL+FR"),
        ("2.1", "FL+FR+LFE"),
        ("3.0", "FL+FR+FC"),
        ("3.1", "FL+FR+FC+LFE"),
        ("4.0", "FL+FR+FC+BC"),
        ("quad", "FL+FR+BL+BR"),
        ("quad(side)", "FL+FR+SL+SR"),
        ("4.1", "FL+FR+FC+LFE+BC"),
        ("5.0", "FL+FR+FC+BL+BR"),
        ("5.0(side)", "FL+FR+FC+SL+SR"),
        ("5.1", "FL+FR+FC+LFE+BL+BR"),
        ("5.1(side)", "FL+FR+FC+LFE+SL+SR"),
        ("6.1", "FL+FR+FC+LFE+BC+SL+SR"),
        ("7.0", "FL+FR+FC+BL+BR+SL+SR"),
        ("7.1", "FL+FR+FC+LFE+BL+BR+SL+SR"),
        ("7.1(wide)", "FL+FR+FC+LFE+BL+BR+FLC+FRC"),
        ("5.1.2", "FL+FR+FC+LFE+SL+SR+TFL+TFR"),
        ("5.1.4", "FL+FR+FC+LFE+SL+SR+TFL+TFR+TBL+TBR"),
        ("7.1.2", "FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR"),
        ("7.1.4", "FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR+TBL+TBR"),
    )
}

# The layout ffmpeg assumes when it is told only a channel count.
FFMPEG_DEFAULT_LAYOUT: Dict[int, str] = {
    1: "mono", 2: "stereo", 3: "2.1", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1",
}

# libpulse PA_CHANNEL_MAP_WAVEEX: the map a client gets when it asks for N channels without
# naming them. ffmpeg's pulse input device does exactly that. Counts missing here are padded
# with aux positions and carry no usable layout. From eight channels on the map depends on
# the libpulse release (17 ends eight channels in side-left/side-right, older ones in the two
# front-of-center positions): this is the older table, so nothing above 5.1 is trusted from
# it. Code that can ask the installed libpulse does that instead.
_WAVEEX_ORDER = (
    "front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right",
    "front-left-of-center", "front-right-of-center", "rear-center", "side-left", "side-right",
    "top-center", "top-front-left", "top-front-center", "top-front-right",
    "top-rear-left", "top-rear-center", "top-rear-right",
)
_WAVEEX_COUNTS = (2, 3, 4, 6, 8, 9, 11, 12, 15, 18)


class SampleFormat(NamedTuple):
    pulse: str      # pulse / parec format name
    codec: str      # ffmpeg PCM codec carrying it without loss
    bits: int       # significant bits per sample
    is_float: bool


SAMPLE_FORMATS: Dict[str, SampleFormat] = {
    f.pulse: f
    for f in (
        SampleFormat("u8", "pcm_u8", 8, False),
        SampleFormat("s16le", "pcm_s16le", 16, False),
        SampleFormat("s24le", "pcm_s24le", 24, False),
        SampleFormat("s24-32le", "pcm_s32le", 24, False),
        SampleFormat("s32le", "pcm_s32le", 32, False),
        SampleFormat("float32le", "pcm_f32le", 32, True),
    )
}


def layout_channels(layout: str) -> Tuple[str, ...]:
    """Channels of a standard layout name or of a custom "FL+FR+…" string."""
    if layout in LAYOUTS:
        return LAYOUTS[layout]
    channels = tuple(layout.split("+"))
    unknown = [c for c in channels if c not in FF_TO_PULSE]
    if unknown or len(set(channels)) != len(channels):
        raise ValueError("unknown channel layout: %r" % (layout,))
    return channels


def layout_name(channels: Sequence[str]) -> str:
    """Standard layout name for exactly these channels in this order, else "FL+FR+…"."""
    wanted = tuple(channels)
    for name, members in LAYOUTS.items():
        if members == wanted:
            return name
    return "+".join(wanted)


def pulse_map_to_ff(channel_map: Sequence[str]) -> Tuple[str, ...]:
    """ffmpeg channel names for a pulse channel map. ValueError on aux/unknown positions."""
    try:
        return tuple(PULSE_TO_FF[p] for p in channel_map)
    except KeyError as exc:
        raise ValueError("channel position without an ffmpeg name: %s" % exc.args[0])


def ff_to_pulse_map(channels: Sequence[str]) -> Tuple[str, ...]:
    """Pulse channel map for ffmpeg channel names."""
    if tuple(channels) == ("FC",):
        return ("mono",)
    try:
        return tuple(FF_TO_PULSE[c] for c in channels)
    except KeyError as exc:
        raise ValueError("channel without a pulse position: %s" % exc.args[0])


def waveex_pulse_map(count: int) -> Optional[Tuple[str, ...]]:
    """The map libpulse assigns to an unnamed N-channel stream, None when it pads with aux."""
    if count == 1:
        return ("mono",)
    if count in _WAVEEX_COUNTS:
        return _WAVEEX_ORDER[:count]
    return None


def ffmpeg_pulse_is_faithful(channels: Sequence[str]) -> bool:
    """Whether `ffmpeg -f pulse -channels N` records these channels unmixed and labels them right.

    A conservative answer for when the installed libpulse cannot be asked. ffmpeg's pulse input
    names no channels: libpulse hands it the WAVEEX map for N and ffmpeg labels the result with
    its own default layout for N. Only where both equal `channels` in every libpulse release
    does the server skip remixing and the stream carry the true layout (mono, stereo, 5.1 back).
    """
    wanted = tuple(channels)
    count = len(wanted)
    waveex = waveex_pulse_map(count)
    default = FFMPEG_DEFAULT_LAYOUT.get(count)
    if waveex is None or default is None:
        return False
    return pulse_map_to_ff(waveex) == wanted and LAYOUTS[default] == wanted
