"""State model of the mock PulseAudio control socket used by `pactl`.

The mock stores everything in one JSON document named by $AFD_MOCK_STATE.  `pactl`
subprocesses mutate it under an exclusive lock, so changes are immediately visible to the
test process that reads the file.  This module is also the test-side helper: builders for
sinks, streams and modules plus a normalised snapshot used to compare before/after state.

Plain dictionary lists are used on purpose: no audio server is contacted and only the
standard library is imported.
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

STATE_VERSION = 1

DEFAULT_FORMAT = "float32le"
DEFAULT_RATE = 48000

# Position order used by libpulse for the common channel counts.
_DEFAULT_CHANNEL_MAPS = {
    1: ("mono",),
    2: ("front-left", "front-right"),
    3: ("front-left", "front-right", "front-center"),
    4: ("front-left", "front-right", "rear-left", "rear-right"),
    6: ("front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right"),
    8: (
        "front-left",
        "front-right",
        "front-center",
        "lfe",
        "rear-left",
        "rear-right",
        "side-left",
        "side-right",
    ),
}


def slow_server() -> None:
    """Answer as slowly as $AFD_MOCK_DELAY_S says (seconds per command; default: at once).

    Running the hermetic suite against a slow server shows whether any test passes only
    because the code under test is quicker than one of its own timers.
    """
    delay = float(os.environ.get("AFD_MOCK_DELAY_S") or 0.0)
    if delay > 0.0:
        time.sleep(delay)


def default_channel_map(channels: int) -> Tuple[str, ...]:
    """Pulse positions for a channel count, deterministic and independent of the host."""
    try:
        return _DEFAULT_CHANNEL_MAPS[channels]
    except KeyError:
        if channels <= 0:
            raise ValueError("channel count must be positive")
        # Deterministic padding: aux0, aux1, ...; afd never creates these as capture sinks.
        return tuple("aux%d" % index for index in range(channels))


def sample_spec(format: str = DEFAULT_FORMAT, rate: int = DEFAULT_RATE,
                channels: int = 2) -> Dict[str, Any]:
    return {"format": format, "rate": int(rate), "channels": int(channels)}


def spec_text(spec: Dict[str, Any]) -> str:
    """Same rendering as pactl's "Sample Specification" field."""
    return "%s %dch %dHz" % (spec["format"], spec["channels"], spec["rate"])


def channel_map_text(channel_map: Iterable[str]) -> str:
    return ",".join(channel_map)


def make_sink(index: int, name: str, format: str = DEFAULT_FORMAT, rate: int = DEFAULT_RATE,
              channel_map: Optional[Iterable[str]] = None, state: str = "IDLE",
              description: Optional[str] = None, owner_module: Optional[int] = None,
              monitor_source: Optional[str] = None,
              properties: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    positions = tuple(channel_map) if channel_map is not None else default_channel_map(2)
    if not positions:
        raise ValueError("sink needs at least one channel")
    return {
        "index": int(index),
        "name": name,
        "description": description if description is not None else name,
        "driver": "PipeWire",
        "sample_spec": sample_spec(format, rate, len(positions)),
        "channel_map": list(positions),
        "monitor_source": monitor_source if monitor_source is not None else name + ".monitor",
        "state": state,
        "mute": False,
        "volume_percent": 100.0,
        "owner_module": owner_module,
        "properties": dict(properties or {}),
    }


def make_source(index: int, name: str, sink: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "index": int(index),
        "name": name,
        "description": "Monitor of %s" % sink.get("description", sink["name"]),
        "driver": "PipeWire",
        "sample_spec": dict(sink["sample_spec"]),
        "channel_map": list(sink["channel_map"]),
        "monitor_of_sink": sink["name"],
        "owner_module": sink.get("owner_module"),
        "state": "IDLE",
        "mute": False,
        "volume_percent": 100.0,
        "properties": {"device.description": "Monitor of %s" % sink["name"]},
    }


def make_stream(index: int, sink: Optional[str], format: str = DEFAULT_FORMAT,
                rate: int = DEFAULT_RATE, channel_map: Optional[Iterable[str]] = None,
                app_name: str = "mock-app", app_binary: str = "mock-app",
                pid: Optional[int] = None, media_name: str = "mock-stream",
                corked: bool = False, muted: bool = False,
                volume_percent: Optional[float] = 100.0,
                properties: Optional[Dict[str, str]] = None,
                channelmix: Optional[Dict[str, Any]] = None,
                links_to: Optional[str] = None,
                links_after_listings: Optional[int] = None) -> Dict[str, Any]:
    """A playback stream.

    `sink=None` is a stream the server has not linked yet. `pactl list sink-inputs` shows it
    without a sink `links_after_listings` times (for ever, when None); the listing after
    those shows it linked to the sink `links_to` it asked for, or to whatever is the default
    sink at that moment when it asked for none. Counting listings instead of time keeps the
    order of events the same on a fast and on a slow machine.
    """
    positions = tuple(channel_map) if channel_map is not None else default_channel_map(2)
    props = {
        "application.name": app_name,
        "application.process.binary": app_binary,
        "media.name": media_name,
        "media.class": "Stream/Output/Audio",
        "object.id": str(index),
        "object.serial": str(index),
    }
    # PipeWire's defaults: the switch is on, but nothing is synthesized without a method.
    mixer = {
        "channelmix.upmix": True,
        "channelmix.upmix-method": "none",
        "channelmix.fc-cutoff": 0.0,
        "channelmix.lfe-cutoff": 0.0,
    }
    mixer.update(channelmix or {})
    # A stream created with mixer settings lists them among its properties.
    for key, value in (channelmix or {}).items():
        props[key] = str(value).lower() if isinstance(value, bool) else str(value)
    if pid is not None:
        props["application.process.id"] = str(pid)
    if links_to:
        props["target.object"] = links_to
    props.update(properties or {})
    return {
        "index": int(index),
        "sink": sink,
        "links_to": links_to,
        "unlinked_listings": None if sink is not None else links_after_listings,
        "driver": "PipeWire",
        "sample_spec": sample_spec(format, rate, len(positions)),
        "channel_map": list(positions),
        "corked": bool(corked),
        "mute": bool(muted),
        "volume_percent": volume_percent,
        "properties": props,
        "channelmix": mixer,
    }


def make_module(index: int, name: str, argument: str = "") -> Dict[str, Any]:
    return {"index": int(index), "name": name, "argument": argument}


def new_state(default_sink: str = "speakers") -> Dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "server": {
            "name": "PulseAudio (on PipeWire mock)",
            "version": "15.0.0",
            "default_sink": default_sink,
            "default_source": "",
            "default_spec": sample_spec(DEFAULT_FORMAT, DEFAULT_RATE, 2),
            "clock": {"rate": DEFAULT_RATE, "allowed": [DEFAULT_RATE], "force": 0},
        },
        "sinks": [],
        "sources": [],
        "sink_inputs": [],
        "modules": [],
        # Explicit fixture indexes stay readable; allocations start well above them.
        "next_index": 100,
        "next_module": 1000,
    }


# --- file IO ---------------------------------------------------------------------------------

def read_state(path: Union[str, os.PathLike]) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict) or "sinks" not in state:
        raise ValueError("malformed mock pactl state: %r" % (path,))
    return state


def write_state(path: Union[str, os.PathLike], state: Dict[str, Any]) -> None:
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".pactl-state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=1, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


@contextmanager
def state_transaction(path: Union[str, os.PathLike]):
    """Yield mutable state under the same lock the mock executable uses."""
    path = os.fspath(path)
    lock_path = path + ".lock"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        state = read_state(path)
        yield state
        write_state(path, state)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def update_state(path: Union[str, os.PathLike], mutator) -> Dict[str, Any]:
    state = read_state(path)
    mutator(state)
    write_state(path, state)
    return state


# --- lookup and mutation helpers -------------------------------------------------------------

def alloc_index(state: Dict[str, Any]) -> int:
    used = [int(obj["index"]) for key in ("sinks", "sources", "sink_inputs")
            for obj in state.get(key, [])]
    next_index = max([int(state.get("next_index", 0))] + [value + 1 for value in used])
    state["next_index"] = next_index + 1
    return next_index


def alloc_module_index(state: Dict[str, Any]) -> int:
    used = [int(module["index"]) for module in state.get("modules", [])]
    next_index = max([int(state.get("next_module", 1000))] + [value + 1 for value in used])
    state["next_module"] = next_index + 1
    return next_index


def find_sink(state: Dict[str, Any], reference: Union[int, str]) -> Optional[Dict[str, Any]]:
    """A sink the way pactl resolves an argument: digits are an index, anything else a name."""
    if isinstance(reference, int) or (isinstance(reference, str) and reference.isdigit()):
        wanted = int(reference)
        for sink in state.get("sinks", []):
            if int(sink["index"]) == wanted:
                return sink
        return None
    return sink_named(state, reference)


def sink_named(state: Dict[str, Any], name: Optional[str]) -> Optional[Dict[str, Any]]:
    """A sink by its exact name, also when the name is made of digits."""
    for sink in state.get("sinks", []):
        if sink["name"] == name:
            return sink
    return None


def find_source(state: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for source in state.get("sources", []):
        if source["name"] == name:
            return source
    return None


def find_stream(state: Dict[str, Any], index: int) -> Optional[Dict[str, Any]]:
    for stream in state.get("sink_inputs", []):
        if int(stream["index"]) == int(index):
            return stream
    return None


def find_module(state: Dict[str, Any], index: int) -> Optional[Dict[str, Any]]:
    for module in state.get("modules", []):
        if int(module["index"]) == int(index):
            return module
    return None


def count_listing(state: Dict[str, Any]) -> None:
    """One `pactl list sink-inputs`: count it, and let the session manager link what is due."""
    state["sink_input_listings"] = int(state.get("sink_input_listings", 0)) + 1
    for stream in state.get("sink_inputs", []):
        remaining = stream.get("unlinked_listings")
        if stream.get("sink") is not None or remaining is None:
            continue
        if remaining > 0:
            stream["unlinked_listings"] = remaining - 1
            continue
        target = stream.get("links_to") or default_sink_name(state)
        if sink_named(state, target) is not None:
            stream["sink"] = target
            stream["unlinked_listings"] = None


def sink_name_of(state: Dict[str, Any], stream: Dict[str, Any]) -> str:
    ref = stream.get("sink")
    # Streams are stored with the name of their sink; None is a stream not linked yet.
    return ref if sink_named(state, ref) is not None else ""


def default_sink_name(state: Dict[str, Any]) -> str:
    return state.get("server", {}).get("default_sink", "")


def add_sink(state: Dict[str, Any], sink: Dict[str, Any],
             with_monitor: bool = True) -> Dict[str, Any]:
    if sink_named(state, sink["name"]) is not None or find_sink(state, int(sink["index"])) is not None:
        raise ValueError("duplicate sink: %s" % sink["name"])
    state.setdefault("sinks", []).append(sink)
    if with_monitor and not find_source(state, sink["monitor_source"]):
        state.setdefault("sources", []).append(make_source(alloc_index(state), sink["monitor_source"], sink))
    return sink


def add_stream(state: Dict[str, Any], stream: Dict[str, Any]) -> Dict[str, Any]:
    if find_stream(state, int(stream["index"])) is not None:
        raise ValueError("duplicate sink-input: %s" % stream["index"])
    state.setdefault("sink_inputs", []).append(stream)
    return stream


def add_module(state: Dict[str, Any], module: Dict[str, Any]) -> Dict[str, Any]:
    if find_module(state, int(module["index"])) is not None:
        raise ValueError("duplicate module: %s" % module["index"])
    state.setdefault("modules", []).append(module)
    return module


def remove_sink(state: Dict[str, Any], reference: Union[int, str]) -> Optional[Dict[str, Any]]:
    sink = find_sink(state, reference)
    if sink is None:
        return None
    name = sink["name"]
    state["sinks"] = [item for item in state.get("sinks", []) if item["name"] != name]
    state["sources"] = [item for item in state.get("sources", [])
                        if item.get("monitor_of_sink") != name]
    fallback = default_sink_name(state)
    if fallback == name or find_sink(state, fallback) is None:
        remaining = state.get("sinks", [])
        fallback = remaining[0]["name"] if remaining else ""
        state.setdefault("server", {})["default_sink"] = fallback
    for stream in state.get("sink_inputs", []):
        if stream.get("sink") == name:
            stream["sink"] = fallback
    return sink


# --- snapshots -------------------------------------------------------------------------------

def snapshot(path: Union[str, os.PathLike]) -> Dict[str, Any]:
    """Normalised observable state, suitable for exact before/after comparison.

    Modules are a sorted (name, argument) multiset: the identity afd's ownership rule uses.
    Sinks and streams keep the fields the server contract exposes plus their placement.
    """
    state = read_state(path)
    sinks: Dict[str, Any] = {}
    for sink in state.get("sinks", []):
        sinks[sink["name"]] = {
            "index": int(sink["index"]),
            "spec": tuple(sink["sample_spec"][key] for key in ("format", "rate", "channels")),
            "channel_map": tuple(sink["channel_map"]),
            "monitor_source": sink["monitor_source"],
            "owner_module": sink.get("owner_module"),
        }
    streams: Dict[int, Any] = {}
    for stream in state.get("sink_inputs", []):
        props = stream.get("properties", {})
        streams[int(stream["index"])] = {
            "sink": sink_name_of(state, stream),
            "spec": tuple(stream["sample_spec"][key] for key in ("format", "rate", "channels")),
            "channel_map": tuple(stream["channel_map"]),
            "app_name": props.get("application.name", ""),
            "app_binary": props.get("application.process.binary", ""),
            "media_name": props.get("media.name", ""),
            "pid": props.get("application.process.id"),
            "corked": bool(stream.get("corked")),
            "muted": bool(stream.get("mute")),
            "upmix": stream.get("channelmix", {}).get("channelmix.upmix"),
        }
    modules = tuple(sorted((module["name"], module["argument"])
                           for module in state.get("modules", [])))
    module_objects = tuple(sorted(
        (int(module["index"]), module["name"], module["argument"])
        for module in state.get("modules", [])
    ))
    sources = {
        source["name"]: {
            "index": int(source["index"]),
            "monitor_of_sink": source.get("monitor_of_sink"),
            "spec": tuple(source["sample_spec"][key] for key in ("format", "rate", "channels")),
            "channel_map": tuple(source["channel_map"]),
        }
        for source in state.get("sources", [])
    }
    return {
        "default_sink": default_sink_name(state),
        "sinks": sinks,
        "sources": sources,
        "streams": streams,
        "modules": modules,
        "module_objects": module_objects,
    }


def placement(snap: Dict[str, Any]) -> Dict[str, Any]:
    """Placement-only projection: where each stream is and which modules exist."""
    return {
        "default_sink": snap["default_sink"],
        "streams": {index: info["sink"] for index, info in snap["streams"].items()},
        "modules": snap["modules"],
    }


def module_argument_tokens(argument: str) -> Dict[str, str]:
    """key=value pairs of a module argument string; first occurrence wins."""
    result: Dict[str, str] = {}
    for token in argument.split():
        if "=" in token:
            key, value = token.split("=", 1)
            result.setdefault(key, value)
    return result


def modules_named(snap_or_state: Dict[str, Any], name: str) -> List[Tuple[str, str]]:
    """(name, argument) pairs for modules with this name, from a snapshot or raw state."""
    if "modules" in snap_or_state and isinstance(snap_or_state["modules"], tuple):
        return [entry for entry in snap_or_state["modules"] if entry[0] == name]
    return [(module["name"], module["argument"])
            for module in snap_or_state.get("modules", []) if module["name"] == name]
