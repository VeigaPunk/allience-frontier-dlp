"""Pure parsers for the text and JSON output of ``pactl``.

Nothing in this module runs a command: ``afd.server`` captures the output of
``pactl -f json info``, ``pactl info``, ``pactl -f json list sinks``,
``pactl list sinks``, ``pactl -f json list sink-inputs`` and
``pactl list sink-inputs`` and hands the text to these functions.

The text formats are the pactl dialect: fields are indented with one tab,
property blocks with two, and a property value is wrapped in double quotes.
pactl itself writes a literal double quote as ``\\"`` and a literal newline as
a real line break inside the quotes; compatible writers also emit conventional
``\\\\``, ``\\n`` and ``\\t`` escapes.  Parsing tracks whether a quote is open,
so lines inside an open value are never mistaken for properties or fields.
"""

from __future__ import annotations

import json
import re
from typing import Dict, List, Mapping, Optional, Tuple

from afd.contracts import SampleSpec, Sink, Stream
from afd.formats import SAMPLE_FORMATS, pulse_map_to_ff

_HEADING_RE = re.compile(r"^(Sink Input|Sink|Source) #(\d+)\s*$")
_FIELD_RE = re.compile(r"^\t([^:\t][^:]*):[ \t]*(.*)$")
_PROPERTY_RE = re.compile(r"^\t\t(.+?) = (.*)$")
_SPEC_RE = re.compile(r"^\s*(\S+)\s+(\d+)\s*ch\s+(\d+)\s*Hz\s*$")
_PERCENT_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")
_VOLUME_PERCENT_RE = re.compile(r"/\s*(-?\d+(?:\.\d+)?)\s*%")


# --- info -----------------------------------------------------------------------------------


def parse_info_json(text: str) -> Dict[str, str]:
    """Normalise ``pactl -f json info`` to ``default_sink``, ``server_name``, ``default_rate``."""
    data = _load_json(text)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("pactl info JSON is not an object")
    return {
        "default_sink": _as_string(data.get("default_sink_name")),
        "server_name": _as_string(data.get("server_name")),
        "default_rate": _spec_rate(data.get("default_sample_specification")),
    }


def parse_info_text(text: str) -> Dict[str, str]:
    """Normalise ``pactl info`` to ``default_sink``, ``server_name``, ``default_rate``."""
    fields = _top_level_fields(text)
    return {
        "default_sink": fields.get("Default Sink", ""),
        "server_name": fields.get("Server Name", ""),
        "default_rate": _spec_rate(fields.get("Default Sample Specification")),
    }


def _spec_rate(value: object) -> str:
    match = _SPEC_RE.match(_as_string(value))
    return match.group(3) if match else ""


# --- sinks ----------------------------------------------------------------------------------


def parse_sinks_json(text: str, default_sink: str) -> Tuple[Sink, ...]:
    """Parse ``pactl -f json list sinks``."""
    entries = _load_json_array(text, "sinks")
    return tuple(_sink_from_json(entry, default_sink) for entry in entries)


def parse_sinks_text(text: str, default_sink: str) -> Tuple[Sink, ...]:
    """Parse ``pactl list sinks``."""
    sinks = []
    for index, fields, properties in _text_blocks(text, "Sink"):
        name = fields.get("Name", "")
        channel_map = _channel_map(fields.get("Channel Map"))
        sinks.append(
            Sink(
                index=index,
                name=name,
                description=fields.get("Description", ""),
                spec=_parse_spec(fields.get("Sample Specification", "")),
                channels=_ff_channels(channel_map),
                channel_map=channel_map,
                monitor_source=fields.get("Monitor Source", ""),
                state=fields.get("State", ""),
                is_default=name == default_sink,
                properties=properties,
            )
        )
    return tuple(sinks)


# --- streams --------------------------------------------------------------------------------


def parse_streams_json(text: str) -> Tuple[Stream, ...]:
    """Parse ``pactl -f json list sink-inputs``."""
    entries = _load_json_array(text, "sink inputs")
    return tuple(_stream_from_json(entry) for entry in entries)


def parse_streams_text(text: str) -> Tuple[Stream, ...]:
    """Parse ``pactl list sink-inputs``."""
    streams = []
    for index, fields, properties in _text_blocks(text, "Sink Input"):
        channel_map = _channel_map(fields.get("Channel Map"))
        streams.append(
            Stream(
                index=index,
                sink_name=fields.get("Sink", ""),
                spec=_parse_spec(fields.get("Sample Specification", "")),
                channels=_ff_channels(channel_map),
                channel_map=channel_map,
                app_name=properties.get("application.name", ""),
                app_binary=properties.get("application.process.binary", ""),
                pid=_parse_pid(properties.get("application.process.id")),
                media_name=properties.get("media.name", ""),
                corked=fields.get("Corked", "").strip().lower() == "yes",
                muted=fields.get("Mute", "").strip().lower() == "yes",
                volume_percent=_volume_from_text(fields.get("Volume")),
                properties=properties,
            )
        )
    return tuple(streams)


# --- JSON helpers ---------------------------------------------------------------------------


def _load_json(text: str):
    if not text.strip():
        return None
    return json.loads(text)


def _load_json_array(text: str, what: str) -> List[object]:
    data = _load_json(text)
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError("pactl %s JSON is not a list" % what)
    return data


def _sink_from_json(entry: Mapping[str, object], default_sink: str) -> Sink:
    if not isinstance(entry, dict):
        raise ValueError("pactl sink entry is not an object")
    name = _as_string(entry.get("name"))
    channel_map = _channel_map(entry.get("channel_map"))
    return Sink(
        index=_as_index(entry.get("index"), "sink"),
        name=name,
        description=_as_string(entry.get("description")),
        spec=_parse_spec(_first_string(entry, "sample_specification", "sample_spec")),
        channels=_ff_channels(channel_map),
        channel_map=channel_map,
        monitor_source=_as_string(entry.get("monitor_source")),
        state=_as_string(entry.get("state")),
        is_default=name == default_sink,
        properties=_properties(entry.get("properties")),
    )


def _stream_from_json(entry: Mapping[str, object]) -> Stream:
    if not isinstance(entry, dict):
        raise ValueError("pactl sink-input entry is not an object")
    properties = _properties(entry.get("properties"))
    channel_map = _channel_map(entry.get("channel_map"))
    sink = entry.get("sink")
    if sink is None:
        sink = entry.get("sink_name")
    return Stream(
        index=_as_index(entry.get("index"), "sink input"),
        # pactl reports the sink index here; the server resolves it against list_sinks().
        sink_name=_as_string(sink),
        spec=_parse_spec(_first_string(entry, "sample_specification", "sample_spec")),
        channels=_ff_channels(channel_map),
        channel_map=channel_map,
        app_name=properties.get("application.name", ""),
        app_binary=properties.get("application.process.binary", ""),
        pid=_parse_pid(properties.get("application.process.id")),
        media_name=properties.get("media.name", ""),
        corked=_as_bool(entry.get("corked")),
        muted=_as_bool(entry.get("mute")),
        volume_percent=_volume_from_json(entry.get("volume")),
        properties=properties,
    )


def _first_string(entry: Mapping[str, object], *keys: str) -> str:
    for key in keys:
        value = entry.get(key)
        if value is not None:
            return _as_string(value)
    return ""


def _as_string(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _as_index(value: object, what: str) -> int:
    if isinstance(value, bool):
        raise ValueError("invalid %s index: %r" % (what, value))
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("invalid %s index: %r" % (what, value))


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("yes", "true", "1")
    return bool(value)


def _properties(value: object) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): _as_string(item) for key, item in value.items()}


def _channel_map(value: object) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        names = [_as_string(item) for item in value]
    else:
        names = [part.strip() for part in _as_string(value).split(",")]
    return tuple(name for name in names if name)


def _ff_channels(channel_map: Tuple[str, ...]) -> Tuple[str, ...]:
    if not channel_map:
        return ()
    try:
        return pulse_map_to_ff(channel_map)
    except ValueError:
        return ()


def _parse_spec(value: object) -> SampleSpec:
    match = _SPEC_RE.match(_as_string(value))
    if match is None:
        raise ValueError("unrecognised sample specification: %r" % (value,))
    sample_format, channels, rate = match.groups()
    if sample_format not in SAMPLE_FORMATS:
        raise ValueError("unsupported sample format: %r" % (sample_format,))
    return SampleSpec(format=sample_format, rate=int(rate), channels=int(channels))


def _parse_pid(value: Optional[str]) -> Optional[int]:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _parse_percent(value: object) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    match = _PERCENT_RE.match(_as_string(value).strip())
    if match is None:
        return None
    return float(match.group(1))


def _volume_from_json(value: object) -> Optional[float]:
    if not isinstance(value, dict):
        return None
    percents = []
    for channel in value.values():
        if isinstance(channel, dict):
            percent = _parse_percent(channel.get("value_percent"))
        else:
            percent = _parse_percent(channel)
        if percent is not None:
            percents.append(percent)
    if not percents:
        return None
    return max(percents)


def _volume_from_text(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    percents = [float(match) for match in _VOLUME_PERCENT_RE.findall(value)]
    if not percents:
        return None
    return max(percents)


# --- text helpers ---------------------------------------------------------------------------


def _top_level_fields(text: str) -> Dict[str, str]:
    fields = {}
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if not line or line[0].isspace():
            continue
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _text_blocks(
    text: str, heading: str
) -> List[Tuple[int, Dict[str, str], Dict[str, str]]]:
    """Split a ``pactl list`` dump into blocks of the requested heading.

    Each block is ``(index, fields, properties)``.  Property parsing keeps
    track of open quotes and only resumes at a dedent, so neither a continued
    value nor the ``Ports`` section can be mistaken for properties.
    """
    lines = [line.rstrip("\r") for line in text.split("\n")]
    blocks = []
    position = 0
    while position < len(lines):
        match = _HEADING_RE.match(lines[position])
        if match is None or match.group(1) != heading:
            position += 1
            continue

        index = int(match.group(2))
        fields: Dict[str, str] = {}
        properties: Dict[str, str] = {}
        in_properties = False
        position += 1

        while position < len(lines):
            line = lines[position]
            if _HEADING_RE.match(line):
                break

            if in_properties:
                if line.startswith("\t\t"):
                    property_match = _PROPERTY_RE.match(line)
                    if property_match is None:
                        position += 1
                        continue
                    key = property_match.group(1).strip()
                    tail = property_match.group(2)
                    if tail.startswith('"'):
                        value, position = _quoted_value(lines, position, tail)
                    else:
                        value = tail.strip()
                        position += 1
                    properties[key] = value
                    continue
                in_properties = False

            if line.startswith("\t"):
                field_match = _FIELD_RE.match(line)
                if field_match is not None:
                    key = field_match.group(1).strip()
                    value = field_match.group(2).strip()
                    if key == "Properties":
                        in_properties = True
                    else:
                        fields[key] = value
                position += 1
                continue

            if line.strip():
                break
            position += 1

        blocks.append((index, fields, properties))
    return blocks


def _quoted_value(
    lines: List[str], position: int, tail: str
) -> Tuple[str, int]:
    """Read a property value starting at ``tail`` (which begins with a quote).

    Returns the decoded value and the position of the first line after the
    property.  A value may span physical lines; every line break inside the
    quotes is part of the value.  Both the escapes pactl emits itself and
    conventional C-style escapes are decoded; any other backslash is literal.
    """
    value: List[str] = []
    chunk = tail[1:]
    while True:
        cursor = 0
        while cursor < len(chunk):
            character = chunk[cursor]
            if character == '"':
                if value and value[-1] == "\\" and not _ends_property(
                    lines, position, chunk, cursor
                ):
                    value.append('"')
                    cursor += 1
                    continue
                return _unescape_property("".join(value)), position + 1
            value.append(character)
            cursor += 1

        value.append("\n")
        position += 1
        if position >= len(lines):
            return _unescape_property("".join(value)), position
        chunk = lines[position]


def _ends_property(
    lines: List[str], position: int, chunk: str, cursor: int
) -> bool:
    """Tell a closing quote from an escaped quote before a line break.

    A value that itself ends with a backslash is printed as ``"value\\"``;
    the closing quote is then preceded by a backslash.  Treat it as closing
    when the next line clearly starts a new property, field, heading or the
    document ends; otherwise the quote is an escaped quote and the value
    continues on the next line.
    """
    if chunk[cursor + 1 :].strip():
        return False
    following = position + 1
    if following >= len(lines):
        return True
    line = lines[following]
    if not line.strip():
        return True
    if _HEADING_RE.match(line) or _FIELD_RE.match(line):
        return True
    if _PROPERTY_RE.match(line):
        return True
    return False


def _unescape_property(raw: str) -> str:
    """Decode ``\\"``, ``\\\\``, ``\\n``, ``\\t`` and ``\\r`` in a property value."""
    result = []
    position = 0
    while position < len(raw):
        character = raw[position]
        if character == "\\" and position + 1 < len(raw):
            escaped = raw[position + 1]
            if escaped == "\\":
                result.append("\\")
                position += 2
                continue
            if escaped == '"':
                result.append('"')
                position += 2
                continue
            if escaped == "n":
                result.append("\n")
                position += 2
                continue
            if escaped == "t":
                result.append("\t")
                position += 2
                continue
            if escaped == "r":
                result.append("\r")
                position += 2
                continue
        result.append(character)
        position += 1
    return "".join(result)
