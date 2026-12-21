"""Sink discovery, stream isolation and journaled audio-server restoration."""
from __future__ import annotations

import os
import re
import select
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from afd.contracts import (
    AfdError,
    Busy,
    MissingDependency,
    RestoreReport,
    SampleSpec,
    Sink,
    Stream,
    TapRequest,
    TargetNotFound,
    capture_sink_name,
)
from afd.formats import (
    SAMPLE_FORMATS,
    ff_to_pulse_map,
    layout_channels,
    layout_name,
    pulse_map_to_ff,
)
from afd.server import pipewire
from afd.server.client import PulseClient
from afd.server.journal import Journal, TapLock, process_alive, self_identity

_CAPTURE_FORMAT = "float32le"
_LISTEN_TAG = "afd.listen"
# Sink for a program whose shape is unknown when the sink is created: PipeWire places every
# channel of a narrower stream on its own position and leaves the rest digital silence.
_WIDE_LAYOUT = "7.1"
_STEREO_MAP = ("front-left", "front-right")
# How long a stream may stay without a sink before afd stops waiting for the server to link it.
# PipeWire links a new stream within a few milliseconds.
_LINK_TIMEOUT_S = 2.0


def list_sinks() -> List[Sink]:
    return list(PulseClient().sinks())


def list_streams() -> List[Stream]:
    return list(PulseClient().streams())


def match_streams(streams: Sequence[Stream], selector: str) -> List[Stream]:
    """Match a numeric sink-input index or a case-insensitive application regex."""
    if re.fullmatch(r"[0-9]+", selector):
        wanted = int(selector)
        return [stream for stream in streams if stream.index == wanted]
    try:
        pattern = re.compile(selector, re.IGNORECASE)
    except re.error as exc:
        raise TargetNotFound("invalid stream selector %r: %s" % (selector, exc))
    return [
        stream
        for stream in streams
        if pattern.search(stream.app_name)
        or pattern.search(stream.app_binary)
        or pattern.search(stream.media_name)
    ]


class _Shape(NamedTuple):
    rate: int
    channels: Tuple[str, ...]
    channel_map: Tuple[str, ...]
    format: str = _CAPTURE_FORMAT

    @property
    def spec(self) -> SampleSpec:
        return SampleSpec(self.format, self.rate, len(self.channel_map))


def _shape(rate: int, pulse_map: Sequence[str]) -> _Shape:
    if rate <= 0:
        raise ValueError("capture sample rate must be a positive integer")
    try:
        channels = pulse_map_to_ff(pulse_map)
    except ValueError:
        channels = ()
    return _Shape(rate, channels, tuple(pulse_map))


def _graph_rates(client: PulseClient) -> Optional[pipewire.GraphRates]:
    """Rates PipeWire's graph can run at; the pulse default rate when its tools are missing."""
    rates = pipewire.graph_rates()
    if rates is not None:
        return rates
    try:
        default = int(client.info().get("default_rate") or 0)
    except ValueError:
        default = 0
    return pipewire.GraphRates(default, frozenset((default,))) if default > 0 else None


def _carried_rate(rate: int, graph: Optional[pipewire.GraphRates]) -> int:
    """The rate a program of `rate` reaches a sink at.

    PipeWire resamples a stream to the graph rate before it reaches any sink, whatever rate
    the sink declares. A capture sink at the program's rate would then make the recorder
    resample a second time, so the sink follows the graph instead.
    """
    if graph is None or rate in graph.allowed:
        return rate
    return graph.default


def _label(stream: Stream) -> str:
    name = stream.app_name or stream.app_binary or stream.media_name or "unnamed"
    return "stream %d (%s)" % (stream.index, name)


def _layout_text(channels: Sequence[str], channel_map: Sequence[str]) -> str:
    return layout_name(channels) if channels else ",".join(channel_map)


def _route_warnings(
    stream: Stream, shape: _Shape, on_pipewire: bool, graph: Optional[pipewire.GraphRates]
) -> List[str]:
    """What the server does to a stream whose shape differs from the capture sink's."""
    result: List[str] = []
    label = _label(stream)
    sink_layout = _layout_text(shape.channels, shape.channel_map)
    if stream.channel_map != shape.channel_map:
        own = shlex.quote(_layout_text(stream.channels, stream.channel_map))
        if not stream.channels or not shape.channels:
            result.append(
                "%s has channels without standard positions (%s); the server maps them onto "
                "the %s capture sink by its own rules"
                % (label, ",".join(stream.channel_map), sink_layout)
            )
        elif not on_pipewire:
            result.append(
                "%s is %s but the capture sink is %s: PulseAudio remixes it. "
                "Capture it with --layout %s" % (label, own, sink_layout, own)
            )
        elif stream.channel_map == ("mono",):
            result.append(
                "%s is mono: PipeWire plays it on both front channels of the %s capture sink, "
                "so it is recorded as two identical channels. Capture it with --layout mono"
                % (label, sink_layout)
            )
        else:
            missing = [name for name in stream.channels if name not in shape.channels]
            if missing:
                result.append(
                    "%s plays %s, which the %s capture sink does not have: PipeWire mixes "
                    "them into its other channels. Capture it with --layout %s"
                    % (label, ", ".join(missing), sink_layout, own)
                )
    if stream.spec.rate != shape.rate:
        server = "PipeWire" if on_pipewire else "PulseAudio"
        if graph is not None and stream.spec.rate not in graph.allowed:
            remedy = ("PipeWire carries a stream unresampled only at a rate listed in "
                      "default.clock.allowed-rates")
        else:
            remedy = "Capture it with --rate %d" % stream.spec.rate
        result.append(
            "%s plays at %d Hz but the capture sink runs at %d Hz: %s resamples it. %s"
            % (label, stream.spec.rate, shape.rate, server, remedy)
        )
    if not on_pipewire and stream.spec.format != shape.format:
        own_bits = SAMPLE_FORMATS[stream.spec.format].bits
        sink_bits = SAMPLE_FORMATS[shape.format].bits
        if own_bits > sink_bits:
            result.append(
                "%s plays %s but the capture sink is %s: PulseAudio reduces it to %d bits"
                % (label, stream.spec.format, shape.format, sink_bits)
            )
    return result


def _select_sink(client: PulseClient, name: Optional[str]) -> Sink:
    sinks = client.sinks()
    for sink in sinks:
        if sink.name == name if name else sink.is_default:
            return sink
    wanted = name or client.default_sink()
    if wanted:
        raise TargetNotFound("audio sink %r does not exist; run 'afd devices' to list sinks" % wanted)
    raise TargetNotFound("the audio server has no default sink; specify --sink explicitly")


def _matching(client: PulseClient, selectors: Sequence[str]) -> List[Stream]:
    return _select(client.streams(), selectors) if selectors else []


def _select(streams: Sequence[Stream], selectors: Sequence[str]) -> List[Stream]:
    found: Dict[int, Stream] = {}
    for selector in selectors:
        for stream in match_streams(streams, selector):
            if _is_listen_stream(stream):
                continue
            found[stream.index] = stream
    order = {stream.index: position for position, stream in enumerate(streams)}
    return sorted(found.values(), key=lambda stream: order[stream.index])


def _linked(client: PulseClient, streams: Sequence[Stream]) -> List[Stream]:
    """The same streams as the server lists them once each is connected to a sink.

    A stream is listed a moment before the session manager links it. Until then it has no
    sink (`sink_name` is ""): there is nothing to journal as its origin, and moving it would
    lose where it was going. Streams that ended meanwhile are left out; one that stays
    unlinked past the timeout is returned as it is.
    """
    if all(stream.sink_name for stream in streams):
        return list(streams)
    wanted = [stream.index for stream in streams]
    deadline = time.monotonic() + _LINK_TIMEOUT_S
    while True:
        current = {stream.index: stream for stream in client.streams()}
        found = [current[index] for index in wanted if index in current]
        if all(stream.sink_name for stream in found) or time.monotonic() >= deadline:
            return found
        time.sleep(0.02)


def _requested_sink(client: PulseClient, stream: Stream, capture_name: str) -> str:
    """The existing sink a stream asked to play on when it was created, "" when none."""
    target = stream.properties.get("target.object", "")
    if not target:
        return ""
    for sink in client.sinks():
        if sink.name != capture_name and target in (sink.name, sink.properties.get("object.serial")):
            return sink.name
    return ""


def _is_listen_stream(stream: Stream) -> bool:
    return stream.app_name == _LISTEN_TAG or stream.properties.get("application.name") == _LISTEN_TAG


def _wait_for_match(
    client: PulseClient, selectors: Sequence[str], timeout_s: float
) -> List[Stream]:
    """Wait on server change events, not on a polling loop."""
    process = client.subscribe()
    deadline = time.monotonic() + max(0.0, timeout_s)
    try:
        # Subscribe before this scan so no stream can fall between discovery and
        # the event subscription. This also covers mock/older servers that do not
        # replay pre-subscription events.
        found = _matching(client, selectors)
        if found:
            return found
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or process.stdout is None:
                raise TargetNotFound(
                    "no playback stream matched %s within %.3g seconds"
                    % (", ".join(repr(item) for item in selectors), timeout_s)
                )
            readable, _, _ = select.select([process.stdout], [], [], remaining)
            if not readable:
                continue
            line = process.stdout.readline()
            if not line:
                raise MissingDependency("pactl subscribe ended while waiting for a playback stream")
            if "sink-input" not in line and "server" not in line:
                continue
            found = _matching(client, selectors)
            if found:
                return found
    finally:
        client.end_subscription(process)


def _module_arguments(raw: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    try:
        words = shlex.split(raw)
    except ValueError:
        words = raw.split()
    for word in words:
        if "=" in word:
            key, value = word.split("=", 1)
            result[key] = value
    return result


def _module_is_ours(name: str, raw: str, capture_name: str, journal: Optional[Journal]) -> bool:
    if journal is not None:
        for module in journal.data.get("modules", []):
            expected = " ".join(module.get("args", []))
            if name == module.get("name") and raw.strip() == expected.strip():
                return True
    args = _module_arguments(raw)
    if name == "module-null-sink":
        return args.get("sink_name") == capture_name and "device.description=AFD_Capture" in raw
    if name == "module-loopback":
        return (
            args.get("source") == capture_name + ".monitor"
            and "application.name=%s" % _LISTEN_TAG in raw
        )
    return False


def _our_modules(
    client: PulseClient, capture_name: str, journal: Optional[Journal]
) -> List[Tuple[int, str, str]]:
    return [
        module
        for module in client.modules()
        if _module_is_ours(module[1], module[2], capture_name, journal)
    ]


def _null_arguments(capture_name: str, shape: _Shape) -> List[str]:
    return [
        "sink_name=" + capture_name,
        "format=" + shape.format,
        "rate=%d" % shape.rate,
        "channels=%d" % len(shape.channel_map),
        "channel_map=" + ",".join(shape.channel_map),
        "sink_properties=device.description=AFD_Capture",
    ]


def _listen_arguments(capture_name: str, speakers: str) -> List[str]:
    return [
        "source=" + capture_name + ".monitor",
        "sink=" + speakers,
        "source_dont_move=true",
        "sink_dont_move=true",
        "sink_input_properties=application.name=%s media.name=AFD_Listen" % _LISTEN_TAG,
    ]


def _load(client: PulseClient, journal: Journal, name: str, args: Sequence[str]) -> None:
    entry = {"id": None, "name": name, "args": list(args)}
    journal.data.setdefault("modules", []).append(entry)
    journal.data["pending"] = {"operation": "load-module", "name": name, "args": list(args)}
    journal.save()
    entry["id"] = client.load_module(name, args)
    journal.data["pending"] = None
    journal.save()


def _move(client: PulseClient, journal: Journal, stream: Stream, capture_name: str,
          guessed_origin: Optional[str] = None) -> None:
    """Journal where a stream came from, then move it.

    `guessed_origin` is for a stream the server never linked to a sink: the sink it asked for
    ("" when it asked for none), recorded as a guess so that restore says so.
    """
    streams = journal.data.setdefault("streams", {})
    key = str(stream.index)
    if key not in streams:
        if guessed_origin is None:
            streams[key] = {"origin": stream.sink_name}
        else:
            streams[key] = {"origin": guessed_origin, "guessed": True}
    journal.data["pending"] = {
        "operation": "move-sink-input", "stream": stream.index,
        "origin": streams[key].get("origin"), "destination": capture_name,
    }
    journal.save()
    client.move_stream(stream.index, capture_name)
    journal.data["pending"] = None
    journal.save()


def _set_default(client: PulseClient, journal: Journal, capture_name: str) -> None:
    journal.data["pending"] = {"operation": "set-default-sink", "destination": capture_name}
    journal.save()
    client.set_default_sink(capture_name)
    journal.data["pending"] = None
    journal.save()


def _warn_volume(stream: Stream) -> List[str]:
    result: List[str] = []
    if stream.muted:
        result.append("%s is muted; its monitor captures silence" % _label(stream))
    if stream.volume_percent is not None and abs(stream.volume_percent - 100.0) > 0.01:
        result.append("%s volume is %.1f%%; the monitor includes this attenuation" % (
            _label(stream), stream.volume_percent
        ))
    return result


class TapHandle:
    mode: str
    source: str
    spec: SampleSpec
    channels: Tuple[str, ...]
    sink_name: Optional[str]
    warnings: Tuple[str, ...]

    def __init__(
        self,
        client: PulseClient,
        lock: TapLock,
        journal: Optional[Journal],
        source: str,
        shape: _Shape,
        sink_name: Optional[str],
        watched: str,
        request: TapRequest,
        on_pipewire: bool,
        graph: Optional[pipewire.GraphRates] = None,
    ) -> None:
        self.mode = request.mode
        self.source = source
        self.spec = shape.spec
        self.channels = shape.channels
        self.sink_name = sink_name
        self.warnings = ()
        self._client = client
        self._lock_file = lock
        self._journal = journal
        self._request = request
        self._shape = shape
        self._watched = watched        # the sink whose streams are the captured program
        self._on_pipewire = on_pipewire
        self._graph = graph
        self._wake_read, self._wake_write = os.pipe()
        self._seen: Dict[int, Stream] = {}
        self._seen_lock = threading.Lock()
        self._close_guard = threading.Lock()
        self._close_result: Optional[RestoreReport] = None
        self._watch_stop = threading.Event()
        self._watch_process: Optional[subprocess.Popen] = None
        self._watch_thread: Optional[threading.Thread] = None
        # Streams the server has not linked to a sink yet: index -> when to stop waiting.
        self._unlinked: Dict[int, float] = {}
        self._awaiting_links = False

    def streams(self) -> Tuple[Stream, ...]:
        with self._seen_lock:
            return tuple(self._seen.values())

    def _warn(self, messages: Sequence[str]) -> None:
        fresh = tuple(message for message in messages if message not in self.warnings)
        if fresh:
            self.warnings += fresh

    def _admit(self, streams: Sequence[Stream], landed: bool) -> None:
        """Count streams as captured; `landed` ones were found playing into the capture sink."""
        for stream in streams:
            if stream.index in self._seen:
                continue
            self._warn(_warn_volume(stream))
            # A monitored sink mixes as its owner set it up; only afd's own sink is judged.
            if self._journal is not None:
                self._warn(_route_warnings(
                    stream, self._shape, self._on_pipewire, self._graph))
                if landed:
                    self._guard_upmix(stream, True)
            # Last, so a reader who sees the stream also sees what was found about it.
            with self._seen_lock:
                self._seen[stream.index] = stream

    def _guard_upmix(self, stream: Stream, landed: bool) -> bool:
        """Stop PipeWire from widening a stream that has fewer channels than the capture sink.

        The conversion runs inside the stream's node and follows that node's settings, so the
        only switch is the stream's own. It is journaled and switched back by restore.
        Returns whether the stream's setting was changed.
        """
        journal = self._journal
        if not self._on_pipewire or journal is None:
            return False
        if not set(self._shape.channel_map) - set(stream.channel_map):
            return False
        label = _label(stream)
        own = shlex.quote(_layout_text(stream.channels, stream.channel_map))
        node = stream.properties.get("object.id", "")
        serial = stream.properties.get("object.serial")
        settings = pipewire.upmix(node, serial) if node else None
        if settings is None:
            # The node cannot be read, so it cannot be switched either: nothing to undo later.
            declared = pipewire.declared_upmix(stream.properties)
            if declared.synthesizes:
                reason = (
                    "ended before afd could switch that off" if pipewire.tools_present()
                    else "afd cannot switch that off without pw-dump and pw-cli"
                )
                self._warn([
                    "%s is upmixed by PipeWire (channelmix.upmix-method=%s) and %s: it is "
                    "recorded with synthesized channels. Capture it with --layout %s"
                    % (label, declared.method, reason, own)
                ])
            return False
        if not settings.synthesizes:
            return False
        journal.data.setdefault("upmix", {})[str(stream.index)] = {"node": node}
        journal.data["pending"] = {
            "operation": "disable-upmix", "stream": stream.index, "node": node,
        }
        journal.save()
        switched = pipewire.set_upmix(node, False, serial)
        journal.data["pending"] = None
        journal.save()
        if not switched:
            self._warn([
                "%s is upmixed by PipeWire (channelmix.upmix-method=%s) and afd could not "
                "switch that off: it is recorded with synthesized channels. Capture it with "
                "--layout %s" % (label, settings.method, own)
            ])
        elif landed:
            self._warn([
                "%s started with PipeWire upmixing on (channelmix.upmix-method=%s): afd "
                "switched it off, but the first moments of that stream were recorded with "
                "synthesized channels" % (label, settings.method)
            ])
        return switched

    def _capture(self, stream: Stream) -> None:
        """Move a stream onto the capture sink, unmixed from its first sample there."""
        journal = self._journal
        if journal is None or self.sink_name is None:
            return
        guessed_origin: Optional[str] = None
        if not stream.sink_name:
            # Callers wait for the server to link a stream first; this one never was.
            guessed_origin = _requested_sink(self._client, stream, self.sink_name)
            self._warn([
                "%s was not connected to any output when afd took it, so the output it "
                "belongs to is unknown: after the capture it is put on %s" % (
                    _label(stream),
                    "%s, the output it asked for" % guessed_origin if guessed_origin
                    else "the default output")
            ])
        switched = self._guard_upmix(stream, False)
        try:
            _move(self._client, journal, stream, self.sink_name, guessed_origin)
        except MissingDependency:
            # Not captured after all: it must not keep playing elsewhere without its upmix.
            if switched and pipewire.set_upmix(
                    stream.properties.get("object.id", ""), True,
                    stream.properties.get("object.serial")):
                journal.data.get("upmix", {}).pop(str(stream.index), None)
                journal.save()
            raise
        self._admit((stream,), False)

    def _scan(self, take: bool) -> None:
        streams = self._client.streams()
        # A stream that has just appeared has no sink until the server links it. Whether it
        # is one to follow or one that will land on the tapped sink, that is decided by a
        # later scan; the watcher keeps scanning while any such stream is waited for.
        now = time.monotonic()
        unlinked = {
            stream.index: self._unlinked.get(stream.index, now + _LINK_TIMEOUT_S)
            for stream in streams
            if not stream.sink_name and not _is_listen_stream(stream)
        }
        waiting = {index for index, deadline in unlinked.items() if now < deadline}
        if take:
            # Kept past its deadline, so a stream that never links is waited for only once.
            self._unlinked = unlinked
            self._awaiting_links = bool(waiting)
        if take and self.mode == "isolate" and self._request.follow:
            for stream in _select(streams, self._request.selectors):
                if self._watch_stop.is_set():
                    return
                if stream.sink_name == self.sink_name or stream.index in waiting:
                    continue
                try:
                    self._capture(stream)
                except MissingDependency as exc:
                    self._warn(["could not follow %s: %s" % (_label(stream), exc)])
        self._admit(
            [stream for stream in streams
             if stream.sink_name == self._watched and not _is_listen_stream(stream)],
            take,
        )

    def _watch(self) -> None:
        # `pactl subscribe` connects after it is spawned: one scan follows shortly after the
        # first so a stream that appeared in between is not missed. After that, events only.
        settle: Optional[float] = 0.3
        try:
            # Spawned by this thread, which lives exactly as long as the subscription is read.
            process = self._client.subscribe()
            self._watch_process = process
            if process.stdout is None:
                return
            descriptor = process.stdout.fileno()
            self._scan(True)
            while not self._watch_stop.is_set():
                # The server reports a change when it links a stream; the short wait only
                # bounds how long a stream that never gets linked is waited for.
                timeout = 0.05 if self._awaiting_links else settle
                readable, _, _ = select.select([descriptor, self._wake_read], [], [], timeout)
                if not readable:
                    if timeout == settle:
                        settle = None
                    self._scan(True)
                    continue
                if descriptor not in readable:
                    return
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    if not self._watch_stop.is_set():
                        self._warn(["pactl subscribe ended: streams that start from now on "
                                    "are neither followed nor reported"])
                    return
                lines = chunk.decode("utf-8", "replace").splitlines()
                if any("sink-input" in line and "'remove'" not in line for line in lines):
                    self._scan(True)
        except Exception as exc:
            # Whatever ends the watch, the caller has to learn that tracking stopped.
            if not self._watch_stop.is_set():
                self._warn(["stopped tracking playback streams: %s" % exc])

    def _start_watch(self) -> None:
        self._watch_thread = threading.Thread(
            target=self._watch, name="afd-stream-watch", daemon=True
        )
        self._watch_thread.start()

    def _settle(self, streams: Sequence[Stream]) -> None:
        """Confirm the opening moves.

        PipeWire applies a move asynchronously and its routing policy can undo one that
        races it, which would leave a selected stream uncaptured without any error.
        """
        journal = self._journal
        if journal is None or self.sink_name is None:
            return
        pending = {stream.index: stream for stream in streams}
        for attempt in range(3):
            deadline = time.monotonic() + 0.5
            while pending:
                placed = {stream.index: stream.sink_name for stream in self._client.streams()}
                for index in list(pending):
                    # A stream that ended needs no move either.
                    if placed.get(index, self.sink_name) == self.sink_name:
                        del pending[index]
                if not pending or time.monotonic() >= deadline:
                    break
                time.sleep(0.03)
            if not pending:
                return
            if attempt < 2:
                for stream in pending.values():
                    try:
                        _move(self._client, journal, stream, self.sink_name)
                    except MissingDependency:
                        pass
        self._warn([
            "%s did not stay on the capture sink and is not captured" % _label(stream)
            for stream in pending.values()
        ])

    def _stop_watch(self) -> None:
        self._watch_stop.set()
        # Wakes the watcher even if the subscription's pipe never reports end of file.
        os.write(self._wake_write, b"\0")
        if self._watch_thread is not None:
            # A move already in flight must finish before the final placement
            # pass; pactl calls themselves have bounded timeouts.
            self._watch_thread.join()
        if self._watch_process is not None:
            self._client.end_subscription(self._watch_process)
        os.close(self._wake_read)
        os.close(self._wake_write)

    def close(self) -> RestoreReport:
        with self._close_guard:
            if self._close_result is not None:
                return self._close_result
            self._stop_watch()
            report = RestoreReport()
            try:
                try:
                    # Streams that arrived after the last event was handled still count.
                    self._scan(False)
                except Exception as exc:
                    # Only a census: it must never keep the restore below from running.
                    self._warn(["could not list the captured streams at close: %s" % exc])
                if self._journal is not None:
                    report = _restore(self._client, self._journal)
            finally:
                # _restore retains its journal when final placement or module
                # cleanup failed, so repair() can retry without this handle.
                self._close_result = report
                self._lock_file.release()
            return self._close_result


@contextmanager
def _restore_step(journal: Journal, operation: str, **details: Any) -> Iterator[None]:
    """Make a second crash during restore just as recoverable as the first."""
    pending = {"operation": operation}
    pending.update(details)
    journal.data["pending"] = pending
    journal.save()
    try:
        yield
    finally:
        journal.data["pending"] = None
        journal.save()


def _stream_reaches_sink(
    client: PulseClient, index: int, destination: str, timeout_s: float = 1.0
) -> bool:
    """Wait for PipeWire's asynchronous routing policy to report the move.

    A vanished stream needs no further restoration and counts as satisfied.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        matches = [stream for stream in client.streams() if stream.index == index]
        if not matches or matches[0].sink_name == destination:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.02, remaining))


def _restore(client: PulseClient, journal: Journal) -> RestoreReport:
    """Restore actual current state; every step is safe to repeat after a crash."""
    capture_name = str(journal.data.get("sink_name") or capture_sink_name())
    warnings: List[str] = []
    restored_indices = set()
    default_restored = False
    sinks = client.sinks()
    sink_names = {sink.name for sink in sinks}
    current_default = client.default_sink()
    saved_default = str(journal.data.get("default_sink") or "")

    fallback = saved_default if saved_default in sink_names and saved_default != capture_name else ""
    if not fallback and current_default in sink_names and current_default != capture_name:
        fallback = current_default
    if not fallback:
        fallback = next((sink.name for sink in sinks if sink.name != capture_name), "")

    # A different existing default belongs to the user; only undo our own takeover
    # or recover a default that disappeared with the capture sink.
    if current_default == capture_name or current_default not in sink_names:
        if fallback and current_default != fallback:
            try:
                with _restore_step(journal, "restore-default-sink", destination=fallback):
                    client.set_default_sink(fallback)
                current_default = fallback
                default_restored = True
            except MissingDependency as exc:
                warnings.append("could not restore default sink: %s" % exc)
    if not fallback:
        fallback = current_default if current_default != capture_name else ""

    try:
        current_streams = client.streams()
    except MissingDependency as exc:
        current_streams = ()
        warnings.append("could not enumerate streams during restore: %s" % exc)
    origins = journal.data.get("streams", {})
    destinations: Dict[int, str] = {}
    unresolved = False
    for stream in current_streams:
        known = str(stream.index) in origins
        if (stream.sink_name != capture_name and not known) or _is_listen_stream(stream):
            continue
        saved = origins.get(str(stream.index), {})
        origin = str(saved.get("origin") or "") if isinstance(saved, dict) else ""
        guessed = isinstance(saved, dict) and bool(saved.get("guessed"))
        returns_home = origin in sink_names and origin != capture_name
        destination = origin if returns_home else fallback
        if not destination:
            unresolved = True
            warnings.append("stream %d has no surviving sink to return to" % stream.index)
            continue
        if stream.sink_name == destination:
            continue
        # A stream that does not go back to a sink it is known to have played on may now
        # sound somewhere unexpected: never without saying so.
        if guessed:
            warnings.append(
                "stream %d was not connected to any output when it was captured; it was put "
                "on %s, %s" % (stream.index, destination,
                               "the output it had asked for" if returns_home
                               else "the default output"))
        elif known and not returns_home:
            warnings.append(
                "stream %d came from %s, which no longer exists; it was put on %s"
                % (stream.index, origin or "an unknown output", destination))
        destinations[stream.index] = destination
        try:
            with _restore_step(
                journal, "restore-sink-input", stream=stream.index, destination=destination
            ):
                client.move_stream(stream.index, destination)
            if _stream_reaches_sink(client, stream.index, destination):
                restored_indices.add(stream.index)
        except MissingDependency as exc:
            warnings.append("could not restore stream %d to %s: %s" % (stream.index, destination, exc))

    modules = _our_modules(client, capture_name, journal)
    # Consumers disappear before their capture monitor and sink.
    modules.sort(key=lambda item: 0 if item[1] == "module-loopback" else 1)
    unloaded = 0
    for index, _, _ in modules:
        try:
            with _restore_step(journal, "unload-module", module=index):
                client.unload_module(index)
            unloaded += 1
        except MissingDependency as exc:
            warnings.append("could not unload afd module %d: %s" % (index, exc))

    # Removing a Pulse sink can asynchronously re-home an input whose preceding
    # move is still in flight. Verify final placement by name after module unload;
    # otherwise PipeWire may leave the stream on the machine's default sink.
    restore_failed = unresolved
    if destinations:
        try:
            final_streams = {stream.index: stream for stream in client.streams()}
        except MissingDependency as exc:
            final_streams = {}
            restore_failed = True
            warnings.append("could not verify final stream placement: %s" % exc)
        for index, destination in destinations.items():
            stream = final_streams.get(index)
            if stream is None:
                continue
            if stream.sink_name == destination:
                restored_indices.add(index)
                continue
            try:
                with _restore_step(
                    journal, "verify-restore-sink-input", stream=index, destination=destination
                ):
                    client.move_stream(index, destination)
                if _stream_reaches_sink(client, index, destination):
                    restored_indices.add(index)
                    continue
            except MissingDependency as exc:
                warnings.append("could not finish restoring stream %d to %s: %s" % (index, destination, exc))
            restore_failed = True
            warnings.append("stream %d is on %s instead of restored sink %s" % (
                index, stream.sink_name, destination
            ))

    # Last, so a stream never upmixes into the capture sink on its way out.
    upmix = journal.data.get("upmix")
    if isinstance(upmix, dict) and upmix:
        present: Dict[str, Stream] = {}
        try:
            present = {str(stream.index): stream for stream in client.streams()}
        except MissingDependency as exc:
            upmix = {}
            restore_failed = True
            warnings.append("could not switch PipeWire upmixing back on: %s" % exc)
        for key in list(upmix):
            stream = present.get(key)
            entry = upmix[key]
            node = stream.properties.get("object.id", "") if stream is not None else ""
            # Indexes restart with the server: the same index on another node is not ours.
            if stream is not None and isinstance(entry, dict) and entry.get("node") == node:
                with _restore_step(journal, "enable-upmix", stream=stream.index, node=node):
                    switched = bool(node) and pipewire.set_upmix(
                        node, True, stream.properties.get("object.serial"))
                if not switched:
                    restore_failed = True
                    warnings.append(
                        "could not switch PipeWire upmixing back on for stream %s" % key
                    )
                    continue
            # A stream that ended took its setting with it.
            del upmix[key]

    report = RestoreReport(len(restored_indices), unloaded, default_restored, tuple(warnings))
    if not restore_failed and not _our_modules(client, capture_name, journal):
        journal.discard()
    else:
        journal.save()
    return report


def state() -> str:
    client = PulseClient()
    journal = Journal.load()
    capture_name = str((journal.data if journal else {}).get("sink_name") or capture_sink_name())
    modules = _our_modules(client, capture_name, journal)
    has_capture_sink = any(module[1] == "module-null-sink" for module in modules)
    if journal is not None and has_capture_sink and process_alive(journal.data.get("owner")):
        return "active"
    if journal is not None or modules:
        return "stale"
    return "inactive"


def _repair_unlocked(client: PulseClient) -> RestoreReport:
    journal = Journal.load()
    if journal is None:
        journal = Journal({
            "version": 1, "sink_name": capture_sink_name(), "mode": "repair",
            "owner": {"pid": 0, "start": "0"}, "default_sink": "",
            "streams": {}, "modules": [], "pending": None,
        })
        # Do not create a leftover journal for an already clean repair call.
        if not _our_modules(client, capture_sink_name(), None):
            return RestoreReport()
    return _restore(client, journal)


def repair() -> RestoreReport:
    lock = TapLock()
    try:
        return _repair_unlocked(PulseClient())
    finally:
        lock.release()


def _prepare_journal(
    request: TapRequest, capture_name: str, default_sink: str, upmix: Dict[str, Any]
) -> Journal:
    journal = Journal({
        "version": 1,
        "sink_name": capture_name,
        "mode": request.mode,
        "owner": self_identity(),
        "default_sink": default_sink,
        "streams": {},
        "modules": [],
        "upmix": upmix,
        "pending": None,
    })
    journal.save()
    return journal


def _check_capture_shape(sink: Sink, shape: _Shape) -> None:
    if (sink.channel_map != shape.channel_map or sink.spec.rate != shape.rate
            or sink.spec.format != shape.format):
        raise AfdError(
            "the server created %s as %s %s at %d Hz instead of the requested %s %s at %d Hz"
            % (sink.name, sink.spec.format, ",".join(sink.channel_map), sink.spec.rate,
               shape.format, ",".join(shape.channel_map), shape.rate)
        )


def open_tap(request: TapRequest) -> TapHandle:
    if request.mode not in ("monitor", "isolate", "system", "exec"):
        raise ValueError("unknown tap mode: %r" % (request.mode,))
    lock = TapLock()
    client = PulseClient()
    journal: Optional[Journal] = None
    handle: Optional[TapHandle] = None
    try:
        # A stale crash is recoverable without exposing its capture sink to the new tap.
        current_state = state()
        if current_state == "active":
            raise Busy("another afd tap is active; close it before opening a new one")
        notes: List[str] = []
        owed_upmix: Dict[str, Any] = {}
        if current_state == "stale":
            report = _repair_unlocked(client)
            leftover = Journal.load()
            if leftover is not None:
                if _our_modules(client, capture_sink_name(), leftover):
                    raise AfdError(
                        "an earlier afd capture could not be cleaned up: %s"
                        % ("; ".join(report.warnings) or "its modules are still loaded")
                    )
                # What that capture still owes its streams becomes this tap's to restore.
                owed = leftover.data.get("upmix")
                owed_upmix = dict(owed) if isinstance(owed, dict) else {}
                notes.extend(report.warnings)

        speakers = _select_sink(client, request.sink)
        reference = _select_sink(client, None) if request.mode in ("system", "exec") else speakers
        on_pipewire = "PipeWire" in client.info().get("server_name", "")
        if request.mode == "monitor":
            # Monitor requests cannot reshape the sink: always report its own map
            # and rate, even if isolate-oriented overrides are present.
            # PipeWire's graph is F32. On native PulseAudio retain the sink's own
            # integer format: converting S32 to F32 would lose significant bits.
            sample_format = _CAPTURE_FORMAT if on_pipewire else speakers.spec.format
            shape = _Shape(
                speakers.spec.rate, speakers.channels, speakers.channel_map, sample_format
            )
            handle = TapHandle(client, lock, None, speakers.monitor_source, shape, None,
                               speakers.name, request, on_pipewire)
            handle._warn(notes)
            handle._start_watch()
            return handle

        capture_name = capture_sink_name()
        graph = _graph_rates(client) if on_pipewire else None
        requested_map = (
            ff_to_pulse_map(layout_channels(request.layout)) if request.layout is not None else None
        )
        remixed_by_server = False
        matched: List[Stream] = []
        chosen: Optional[Stream] = None
        if request.mode == "isolate":
            matched = _matching(client, request.selectors)
            if not matched and request.wait_s > 0:
                matched = _wait_for_match(client, request.selectors, request.wait_s)
            if not matched:
                raise TargetNotFound(
                    "no playback stream matched %s; start playback or adjust --app"
                    % ", ".join(repr(selector) for selector in request.selectors)
                )
            # A stream that has just started has no sink yet; its origin is not known before.
            matched = _linked(client, matched)
            if not matched:
                raise TargetNotFound(
                    "the playback stream matching %s ended before it could be captured"
                    % ", ".join(repr(selector) for selector in request.selectors)
                )
            chosen = max(matched, key=lambda stream: (stream.spec.channels, stream.spec.rate))
            pulse_map = requested_map or chosen.channel_map
            natural_rate = chosen.spec.rate
            to_capture = [stream for stream in matched if stream.sink_name != capture_name]
        else:
            # The program is not known yet and a sink cannot be reshaped once it plays.
            if requested_map is not None:
                pulse_map = requested_map
            elif on_pipewire:
                pulse_map = ff_to_pulse_map(layout_channels(_WIDE_LAYOUT))
            else:
                pulse_map = reference.channel_map if request.mode == "system" else _STEREO_MAP
                remixed_by_server = True
            natural_rate = reference.spec.rate
            to_capture = []
        if request.rate and graph is not None and request.rate not in graph.allowed:
            notes.append(
                "the capture sink was requested at %d Hz but PipeWire's graph runs at %d Hz: "
                "everything recorded is resampled to %d Hz"
                % (request.rate, graph.default, request.rate)
            )
        shape = _shape(request.rate or _carried_rate(natural_rate, graph), pulse_map)
        if remixed_by_server:
            notes.append(
                "PulseAudio remixes every stream to its sink's channels and has no switch for "
                "that: the capture sink is %s, and a program with another layout is folded or "
                "widened to it. Pass --layout to capture surround unmixed"
                % _layout_text(shape.channels, shape.channel_map)
            )

        if not on_pipewire:
            native = chosen.spec.format if chosen is not None else reference.spec.format
            if native not in SAMPLE_FORMATS:
                raise AfdError("PulseAudio sample format %r is not supported" % native)
            shape = shape._replace(format=native)
        journal = _prepare_journal(request, capture_name, reference.name, owed_upmix)
        _load(client, journal, "module-null-sink", _null_arguments(capture_name, shape))
        if request.listen:
            _load(client, journal, "module-loopback", _listen_arguments(capture_name, speakers.name))

        created = _select_sink(client, capture_name)
        _check_capture_shape(created, shape)
        # Use the actual source/spec observed after module creation.
        source = created.monitor_source
        actual_shape = _Shape(
            created.spec.rate, created.channels, created.channel_map, created.spec.format
        )
        handle = TapHandle(client, lock, journal, source, actual_shape, capture_name,
                           capture_name, request, on_pipewire, graph)
        handle._warn(notes)
        if chosen is not None and len(
                {(stream.channel_map, stream.spec.rate) for stream in matched}) > 1:
            handle._warn([
                "matched streams have different layouts/rates; the capture sink is shaped "
                "like the widest, %s (%d channels at %d Hz)"
                % (_label(chosen), chosen.spec.channels, chosen.spec.rate)
            ])

        if request.mode == "system":
            # Take the default first so streams started during the move cannot be
            # left behind on the previous default.
            _set_default(client, journal, capture_name)
            # Listed only now: a stream that starts from here on is born on the capture sink.
            # One that has just started may still be on its way there, or to a sink it asked
            # for: which, is known once the server has linked it.
            to_capture = [
                stream for stream in _linked(client, [
                    stream for stream in client.streams()
                    if stream.sink_name != capture_name and not _is_listen_stream(stream)
                ])
                if stream.sink_name != capture_name
            ]
        for stream in to_capture:
            try:
                handle._capture(stream)
            except MissingDependency:
                # A stream that ended while the tap was opening is not a failed capture.
                if any(item.index == stream.index for item in client.streams()):
                    raise
        handle._settle(to_capture)
        handle._start_watch()
        return handle
    except Exception:
        if handle is not None:
            handle.close()
        elif journal is not None:
            _restore(client, journal)
        lock.release()
        raise
