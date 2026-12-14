"""Sink discovery, stream isolation and journaled audio-server restoration."""
from __future__ import annotations

import re
import select
import shlex
import subprocess
import threading
import time
import warnings as python_warnings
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
from afd.formats import SAMPLE_FORMATS, ff_to_pulse_map, layout_channels, pulse_map_to_ff
from afd.server.client import PulseClient
from afd.server.journal import Journal, TapLock, process_alive, self_identity

_CAPTURE_FORMAT = "float32le"
_LISTEN_TAG = "afd.listen"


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


def _shape_for(request: TapRequest, sink: Sink) -> _Shape:
    if request.layout is not None:
        pulse_map = ff_to_pulse_map(layout_channels(request.layout))
    else:
        pulse_map = sink.channel_map
    return _shape(request.rate or sink.spec.rate, pulse_map)


def _shape_for_stream(request: TapRequest, stream: Stream) -> _Shape:
    if request.layout is not None:
        pulse_map = ff_to_pulse_map(layout_channels(request.layout))
    else:
        pulse_map = stream.channel_map
    return _shape(request.rate or stream.spec.rate, pulse_map)


def _select_sink(client: PulseClient, name: Optional[str]) -> Sink:
    sinks = client.sinks()
    wanted = name or client.default_sink()
    for sink in sinks:
        if sink.name == wanted:
            return sink
    if wanted:
        raise TargetNotFound("audio sink %r does not exist; run 'afd devices' to list sinks" % wanted)
    raise TargetNotFound("the audio server has no default sink; specify --sink explicitly")


def _matching(client: PulseClient, selectors: Sequence[str]) -> List[Stream]:
    if not selectors:
        return []
    streams = client.streams()
    found: Dict[int, Stream] = {}
    for selector in selectors:
        for stream in match_streams(streams, selector):
            if _is_listen_stream(stream):
                continue
            found[stream.index] = stream
    order = {stream.index: position for position, stream in enumerate(streams)}
    return sorted(found.values(), key=lambda stream: order[stream.index])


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
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()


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


def _null_arguments(capture_name: str, shape: _Shape, pipewire: bool) -> List[str]:
    properties = "device.description=AFD_Capture"
    if pipewire:
        # These node properties request pass-through routing on PipeWire. Matching
        # stream and sink maps is still what guarantees conversion-free capture.
        properties += " channelmix.upmix=false channelmix.downmix=false"
    return [
        "sink_name=" + capture_name,
        "format=" + shape.format,
        "rate=%d" % shape.rate,
        "channels=%d" % len(shape.channel_map),
        "channel_map=" + ",".join(shape.channel_map),
        "sink_properties=" + properties,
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


def _move(client: PulseClient, journal: Journal, stream: Stream, capture_name: str) -> None:
    streams = journal.data.setdefault("streams", {})
    key = str(stream.index)
    if key not in streams:
        streams[key] = {"origin": stream.sink_name}
    journal.data["pending"] = {
        "operation": "move-sink-input", "stream": stream.index,
        "origin": stream.sink_name, "destination": capture_name,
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


def _warn_volume(stream: Stream) -> Tuple[str, ...]:
    result: List[str] = []
    if stream.muted:
        result.append("stream %d (%s) is muted; its monitor captures silence" % (
            stream.index, stream.app_name or stream.app_binary or "unnamed stream"
        ))
    if stream.volume_percent is not None and abs(stream.volume_percent - 100.0) > 0.01:
        result.append("stream %d (%s) volume is %.1f%%; the monitor includes this attenuation" % (
            stream.index, stream.app_name or stream.app_binary or "unnamed stream", stream.volume_percent
        ))
    return tuple(result)


class TapHandle:
    mode: str
    source: str
    spec: SampleSpec
    channels: Tuple[str, ...]
    sink_name: Optional[str]

    def __init__(
        self,
        client: PulseClient,
        lock: TapLock,
        journal: Optional[Journal],
        source: str,
        shape: _Shape,
        sink_name: Optional[str],
        request: TapRequest,
    ) -> None:
        self.mode = request.mode
        self.source = source
        self.spec = shape.spec
        self.channels = shape.channels
        self.sink_name = sink_name
        self.warnings: Tuple[str, ...] = ()
        self._client = client
        self._lock_file = lock
        self._journal = journal
        self._request = request
        self._seen: Dict[int, Stream] = {}
        self._seen_lock = threading.Lock()
        self._closed = threading.Event()
        self._close_guard = threading.Lock()
        self._close_result: Optional[RestoreReport] = None
        self._follow_stop = threading.Event()
        self._follow_process: Optional[subprocess.Popen] = None
        self._follow_thread: Optional[threading.Thread] = None
        self._follow_warnings: List[str] = []

    def _record(self, streams: Sequence[Stream]) -> None:
        messages: List[str] = []
        with self._seen_lock:
            for stream in streams:
                if stream.index not in self._seen:
                    self._seen[stream.index] = stream
                    messages.extend(_warn_volume(stream))
        if messages:
            self.warnings += tuple(messages)
            for message in messages:
                python_warnings.warn(message, RuntimeWarning, stacklevel=3)

    def streams(self) -> Tuple[Stream, ...]:
        with self._seen_lock:
            return tuple(self._seen.values())

    def _follow(self) -> None:
        process: Optional[subprocess.Popen] = None

        def scan() -> bool:
            try:
                found = _matching(self._client, self._request.selectors)
            except (MissingDependency, TargetNotFound) as exc:
                self._follow_warnings.append(str(exc))
                return True
            fresh = [stream for stream in found if stream.sink_name == self.sink_name]
            movable = [stream for stream in found if stream.sink_name != self.sink_name]
            if self._journal is None:
                return False
            for stream in movable:
                if self._follow_stop.is_set():
                    return False
                try:
                    _move(self._client, self._journal, stream, self.sink_name or "")
                    fresh.append(stream)
                except MissingDependency as exc:
                    self._follow_warnings.append("could not follow stream %d: %s" % (stream.index, exc))
            self._record(fresh)
            return True

        try:
            process = self._client.subscribe()
            self._follow_process = process
            if process.stdout is None or not scan():
                return
            while not self._follow_stop.is_set():
                line = process.stdout.readline()
                if not line:
                    if not self._follow_stop.is_set():
                        self._follow_warnings.append("pactl subscribe ended; stream following stopped")
                    return
                if "sink-input" in line and not scan():
                    return
        except MissingDependency as exc:
            if not self._follow_stop.is_set():
                self._follow_warnings.append(str(exc))
        finally:
            self._follow_process = None

    def _start_follow(self) -> None:
        self._follow_thread = threading.Thread(target=self._follow, name="afd-stream-follow", daemon=True)
        self._follow_thread.start()

    def _stop_follow(self) -> None:
        self._follow_stop.set()
        process = self._follow_process
        if process is not None and process.poll() is None:
            process.terminate()
        if self._follow_thread is not None:
            # A move already in flight must finish before the final placement
            # pass; pactl calls themselves have bounded timeouts.
            self._follow_thread.join()
        if process is not None:
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()

    def close(self) -> RestoreReport:
        with self._close_guard:
            if self._close_result is not None:
                return self._close_result
            self._closed.set()
            self._stop_follow()
            report = RestoreReport()
            try:
                if self._journal is not None:
                    report = _restore(self._client, self._journal)
                    if self._follow_warnings:
                        report = RestoreReport(
                            report.streams_restored, report.modules_unloaded,
                            report.default_sink_restored,
                            report.warnings + tuple(self._follow_warnings),
                        )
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
        destination = origin if origin in sink_names and origin != capture_name else fallback
        if not destination:
            unresolved = True
            warnings.append("stream %d has no surviving sink to return to" % stream.index)
            continue
        if stream.sink_name == destination:
            continue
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

    report = RestoreReport(len(restored_indices), unloaded, default_restored, tuple(warnings))
    if not restore_failed and not _our_modules(client, capture_name, journal):
        journal.discard()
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


def _prepare_journal(request: TapRequest, capture_name: str, default_sink: str) -> Journal:
    journal = Journal({
        "version": 1,
        "sink_name": capture_name,
        "mode": request.mode,
        "owner": self_identity(),
        "default_sink": default_sink,
        "streams": {},
        "modules": [],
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
        if current_state == "stale":
            _repair_unlocked(client)

        speakers = _select_sink(client, request.sink)
        reference = _select_sink(client, None) if request.mode in ("system", "exec") else speakers
        pipewire = "PipeWire" in client.info().get("server_name", "")
        if request.mode == "monitor":
            # Monitor requests cannot reshape the sink: always report its own map
            # and rate, even if isolate-oriented overrides are present.
            # PipeWire's graph is F32. On native PulseAudio retain the sink's own
            # integer format: converting S32 to F32 would lose significant bits.
            sample_format = _CAPTURE_FORMAT if pipewire else speakers.spec.format
            shape = _Shape(
                speakers.spec.rate, speakers.channels, speakers.channel_map, sample_format
            )
            return TapHandle(client, lock, None, speakers.monitor_source, shape, None, request)

        capture_name = capture_sink_name()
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
            chosen = max(matched, key=lambda stream: (stream.spec.channels, stream.spec.rate))
            shape = _shape_for_stream(request, chosen)
            to_capture = [stream for stream in matched if stream.sink_name != capture_name]
            initial = matched
        else:
            if request.mode == "exec" and request.layout is None:
                # A pulse sink cannot change its monitor's channel count after the
                # caller's program connects. Stereo is the only layout that never
                # fabricates centre/LFE/rear channels for the common unknown case;
                # multichannel callers supply layout explicitly before launch.
                shape = _shape(request.rate or reference.spec.rate, ("front-left", "front-right"))
            else:
                shape = _shape_for(request, reference)
            initial = list(client.streams()) if request.mode == "system" else []
            to_capture = [
                stream for stream in initial
                if stream.sink_name != capture_name and not _is_listen_stream(stream)
            ]

        if not pipewire:
            native = chosen.spec.format if chosen is not None else reference.spec.format
            if native not in SAMPLE_FORMATS:
                raise AfdError("PulseAudio sample format %r is not supported" % native)
            shape = shape._replace(format=native)
        journal = _prepare_journal(request, capture_name, reference.name)
        _load(client, journal, "module-null-sink", _null_arguments(capture_name, shape, pipewire))
        if request.listen:
            _load(client, journal, "module-loopback", _listen_arguments(capture_name, speakers.name))

        created = _select_sink(client, capture_name)
        _check_capture_shape(created, shape)
        # Use the actual source/spec observed after module creation.
        source = created.monitor_source
        actual_shape = _Shape(
            created.spec.rate, created.channels, created.channel_map, created.spec.format
        )
        handle = TapHandle(client, lock, journal, source, actual_shape, capture_name, request)

        if request.mode == "system":
            # Take the default first so streams started during the move cannot be
            # left behind on the previous default.
            _set_default(client, journal, capture_name)
        for stream in to_capture:
            _move(client, journal, stream, capture_name)
        handle._record(initial)

        if request.mode == "isolate" and chosen is not None and len(matched) > 1:
            shapes = {(stream.channel_map, stream.spec.rate) for stream in matched}
            if len(shapes) > 1:
                message = "matched streams have different layouts/rates; using widest stream %d (%d channels at %d Hz)" % (
                    chosen.index, chosen.spec.channels, chosen.spec.rate
                )
                handle.warnings += (message,)
                python_warnings.warn(message, RuntimeWarning, stacklevel=2)
        if request.mode == "isolate" and request.follow:
            handle._start_follow()
        return handle
    except Exception:
        if handle is not None:
            handle.close()
        elif journal is not None:
            _restore(client, journal)
        lock.release()
        raise
