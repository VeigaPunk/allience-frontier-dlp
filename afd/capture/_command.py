"""Argument vectors of the recorder pipelines.

Every pipeline ends in one ffmpeg process that copies the captured PCM to its standard output
(the master file, positioned behind its header) and measures levels on a side branch.
ffmpeg is told the channel count only; which channel is which is declared by the master header
and requested from the server by name. That keeps one argument vector valid for every FFmpeg
generation, whose spelling of channel layouts changed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional, Sequence, Tuple

from afd.contracts import SampleSpec
from afd.formats import SAMPLE_FORMATS, ff_to_pulse_map

from ._caf import master_codec, sample_bytes

CLIENT_NAME = "afd"
STREAM_NAME = "afd capture"
METER_FRAMES_PER_SECOND = 10

# PipeWire node properties, ignored by PulseAudio. Without them a capture stream whose source
# goes away is silently re-linked to the default source, and a volume the user once gave the
# stream in a mixer is restored onto it.
_NODE_PROPERTIES = (
    ("node.dont-reconnect", "true"),
    ("node.dont-fallback", "true"),
    ("state.restore-props", "false"),
    ("state.restore-target", "false"),
)
_PW_CHANNELS = {
    "FC": "FC", "FL": "FL", "FR": "FR", "LFE": "LFE", "BL": "RL", "BR": "RR", "BC": "RC",
    "SL": "SL", "SR": "SR", "FLC": "FLC", "FRC": "FRC", "TC": "TC", "TFL": "TFL",
    "TFC": "TFC", "TFR": "TFR", "TBL": "TRL", "TBC": "TRC", "TBR": "TRR",
}
_PW_FORMATS = {"u8": "u8", "s16le": "s16", "s32le": "s32", "float32le": "f32"}


@dataclass(frozen=True)
class CommandPlan:
    backend: str
    recorder: Tuple[str, ...]
    producer: Optional[Tuple[str, ...]] = None
    environment: Dict[str, str] = field(default_factory=dict)

    @property
    def display_command(self) -> Tuple[str, ...]:
        if self.producer is None:
            return self.recorder
        return self.producer + ("|",) + self.recorder


def pulse_properties(inherited: Optional[str]) -> str:
    """Value of PULSE_PROP: stream properties libpulse clients pick up from the environment."""
    ours = " ".join("%s=%s" % item for item in _NODE_PROPERTIES)
    return "%s %s" % (inherited, ours) if inherited else ours


def _meter_graph(rate: int) -> str:
    # The meter reads a second reference to the captured frames; nothing on its branch can
    # reach the samples of the master branch.
    return (
        "[0:a]asplit=2[afd_master][afd_meter];"
        "[afd_meter]asetnsamples=n=%d:pad=0,"
        "astats=metadata=1:reset=1:measure_perchannel=none:"
        "measure_overall=Peak_level+Number_of_samples,"
        "ametadata=mode=print:file='pipe\\:2':direct=1[afd_meter_out]"
    ) % max(1, rate // METER_FRAMES_PER_SECOND)


def _duration(duration_s: Optional[float]) -> Tuple[str, ...]:
    return () if duration_s is None else ("-t", "%.9f" % duration_s)


# Stream analysis tells ffmpeg nothing about PCM whose format it was given, yet it holds the
# first seconds of a live input back before anything is written or metered.
_NO_ANALYSIS = ("-probesize", "32", "-analyzeduration", "0", "-guess_layout_max", "0")


def _pulse_input(source: str, spec: SampleSpec, duration_s: Optional[float]) -> Tuple[str, ...]:
    frame_bytes = spec.channels * sample_bytes(spec.format)
    return _NO_ANALYSIS + (
        # Without a forced codec the device captures signed 16-bit.
        "-c:a", SAMPLE_FORMATS[spec.format].codec,
        "-f", "pulse",
        "-name", CLIENT_NAME,
        "-stream_name", STREAM_NAME,
        "-sample_rate", str(spec.rate),
        "-channels", str(spec.channels),
        "-fragment_size", str(frame_bytes * max(1, spec.rate // 20)),
        # Wall-clock timestamps would let jitter move samples; count them instead.
        "-wallclock", "0",
    ) + _duration(duration_s) + ("-i", source)


def _raw_input(spec: SampleSpec, duration_s: Optional[float]) -> Tuple[str, ...]:
    codec = SAMPLE_FORMATS[spec.format].codec
    return _NO_ANALYSIS + (
        "-f", codec[len("pcm_"):],
        "-ar", str(spec.rate),
        "-ac", str(spec.channels),
    ) + _duration(duration_s) + ("-i", "pipe:0")


def _parec(executable: str, source: str, spec: SampleSpec, channels: Sequence[str]) -> Tuple[str, ...]:
    return (
        executable,
        # Verbose mode reports overruns and the device the stream really is connected to.
        "--verbose",
        "--device=" + source,
        "--format=" + spec.format,
        "--rate=" + str(spec.rate),
        "--channels=" + str(spec.channels),
        "--channel-map=" + ",".join(ff_to_pulse_map(channels)),
        "--client-name=" + CLIENT_NAME,
        "--stream-name=" + STREAM_NAME,
        # Channels are matched by name and never mixed: a position the source lacks stays
        # silent instead of receiving a blend of the others.
        "--no-remix",
        # PulseAudio puts a remembered volume on a stream that names none.
        "--volume=65536",
        "--latency-msec=20",
        "--raw",
    )


def _pw_record(executable: str, source: str, spec: SampleSpec, channels: Sequence[str]) -> Tuple[str, ...]:
    if tuple(channels) == ("FC",):
        channel_map = "MONO"
    else:
        channel_map = ",".join(_PW_CHANNELS[name] for name in channels)
    properties = ["%s=%s" % item for item in _NODE_PROPERTIES]
    properties += ["resample.disable=true", "channelmix.disable=true"]
    target = source
    if source.endswith(".monitor"):
        # A pulse monitor source is not a PipeWire node: address the sink and ask for its
        # monitor ports.
        target = source[:-len(".monitor")]
        properties.insert(0, "stream.capture.sink=true")
    return (
        executable,
        "--target", target,
        "--properties", "{ " + ", ".join(properties) + " }",
        "--format", _PW_FORMATS[spec.format],
        "--rate", str(spec.rate),
        "--channels", str(spec.channels),
        "--channel-map", channel_map,
        "--latency", "20ms",
        "--raw",
        "-",
    )


def build_plan(
    backend: str,
    ffmpeg: str,
    source: str,
    spec: SampleSpec,
    channels: Sequence[str],
    duration_s: Optional[float] = None,
    producer_executable: Optional[str] = None,
    inherited_pulse_properties: Optional[str] = None,
) -> CommandPlan:
    """Pipeline capturing `spec` with `channels` (in master order) from `source`."""
    codec = master_codec(spec.format)
    recorder = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "warning"]
    producer = None
    environment = {"PULSE_PROP": pulse_properties(inherited_pulse_properties)}

    if backend == "ffmpeg-pulse":
        recorder.extend(_pulse_input(source, spec, duration_s))
    elif backend in ("parec", "pw-record"):
        if not producer_executable:
            raise ValueError("the %s backend needs its executable" % backend)
        recorder.extend(_raw_input(spec, duration_s))
        if backend == "parec":
            producer = _parec(producer_executable, source, spec, channels)
        else:
            producer = _pw_record(producer_executable, source, spec, channels)
            environment = {}
    else:
        raise ValueError("unknown capture backend: %s" % backend)

    recorder.extend((
        "-filter_complex", _meter_graph(spec.rate),
        "-map", "[afd_master]",
        "-c:a", codec,
        "-f", codec[len("pcm_"):],
        # One write per packet bounds what a killed recorder can lose.
        "-flush_packets", "1",
        "pipe:1",
        "-map", "[afd_meter_out]",
        "-c:a", codec,
        "-f", "null", "-",
    ))
    return CommandPlan(backend, tuple(recorder), producer, environment)
