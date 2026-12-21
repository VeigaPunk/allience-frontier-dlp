"""Small, synchronous pactl client shared by discovery and routing."""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple

from afd.contracts import MissingDependency, Sink, Stream, tool
from afd.server.parsers import (
    parse_info_json,
    parse_info_text,
    parse_sinks_json,
    parse_sinks_text,
    parse_streams_json,
    parse_streams_text,
)


_PR_SET_PDEATHSIG = 1
try:
    _LIBC: Optional[ctypes.CDLL] = ctypes.CDLL(None)
except OSError:
    _LIBC = None


def _end_with_spawning_thread() -> None:
    """Runs in the child before exec: have the kernel end it when its spawner is gone.

    pactl ignores SIGPIPE, so a subscriber whose reader was killed would otherwise run for
    ever. The signal follows the thread that spawned the child, not the whole process.
    """
    if _LIBC is not None:
        _LIBC.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)


class PulseClient:
    """Run pactl with user-actionable errors and a pre-JSON compatibility path."""

    def __init__(self) -> None:
        self.command = tool("pactl")
        self.json_supported: Optional[bool] = None

    def run(self, args: Sequence[str], timeout: float = 10.0) -> str:
        try:
            completed = subprocess.run(
                [self.command] + list(args),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            raise MissingDependency(
                "pactl was not found; install PulseAudio or PipeWire's pulse compatibility tools"
            )
        except subprocess.TimeoutExpired:
            raise MissingDependency("pactl timed out while contacting the audio server")
        if completed.returncode:
            detail = completed.stderr.strip() or completed.stdout.strip() or "unknown pactl error"
            raise MissingDependency(
                "cannot query the PulseAudio/PipeWire server with pactl %s: %s"
                % (" ".join(args), detail)
            )
        return completed.stdout

    def info(self) -> Dict[str, str]:
        if self.json_supported is not False:
            try:
                result = parse_info_json(self.run(("-f", "json", "info")))
                self.json_supported = True
                return result
            except MissingDependency:
                # pactl < 16 rejects -f json before it looks at the server. A plain
                # info query distinguishes that case from an unreachable server.
                self.run(("info",))
                self.json_supported = False
        return parse_info_text(self.run(("info",)))

    def sinks(self) -> Tuple[Sink, ...]:
        return self._list_sinks(self.default_sink())

    def _list_sinks(self, default: str) -> Tuple[Sink, ...]:
        if self.json_supported:
            return parse_sinks_json(self.run(("-f", "json", "list", "sinks")), default)
        return parse_sinks_text(self.run(("list", "sinks")), default)

    def streams(self) -> Tuple[Stream, ...]:
        if self.json_supported is None:
            self.info()
        if self.json_supported:
            found = parse_streams_json(self.run(("-f", "json", "list", "sink-inputs")))
        else:
            found = parse_streams_text(self.run(("list", "sink-inputs")))
        # pactl reports a sink-input's destination by numeric sink index.
        # The public contract uses names so restoration survives index reuse.
        # A stream exists before the server has connected it to a sink (pactl then prints the
        # invalid index 4294967295), and a sink can vanish between the two listings. Either
        # way the stream has no sink that could be named: its `sink_name` is "".
        by_index = {str(sink.index): sink.name for sink in self._list_sinks("")}
        return tuple(replace(stream, sink_name=by_index.get(stream.sink_name, "")) for stream in found)

    def default_sink(self) -> str:
        return self.info().get("default_sink", "")

    def load_module(self, name: str, args: Sequence[str]) -> int:
        output = self.run(["load-module", name] + list(args)).strip()
        try:
            return int(output.splitlines()[-1].strip())
        except (ValueError, IndexError):
            raise MissingDependency("pactl did not return the id of the loaded " + name)

    def unload_module(self, index: int) -> None:
        self.run(("unload-module", str(index)))

    def move_stream(self, index: int, sink_name: str) -> None:
        target = sink_name
        if sink_name.isdigit():
            # pactl reads an all-digit argument as a sink index, not as a name.
            for sink in self.sinks():
                if sink.name == sink_name:
                    target = str(sink.index)
                    break
            else:
                raise MissingDependency("audio sink %r does not exist" % sink_name)
        self.run(("move-sink-input", str(index), target))

    def set_default_sink(self, name: str) -> None:
        self.run(("set-default-sink", name))

    def modules(self) -> List[Tuple[int, str, str]]:
        """Module ids, names and exactly the argument text pactl reports."""
        result: List[Tuple[int, str, str]] = []
        for line in self.run(("list", "short", "modules")).splitlines():
            fields = line.split("\t", 2)
            if len(fields) < 2:
                continue
            try:
                index = int(fields[0])
            except ValueError:
                continue
            result.append((index, fields[1], fields[2].strip() if len(fields) == 3 else ""))
        return result

    def subscribe(self) -> subprocess.Popen:
        """Start `pactl subscribe`; end it with `end_subscription`.

        Call it from the thread that reads the events: the subscriber ends with that thread.
        """
        try:
            return subprocess.Popen(
                [self.command, "subscribe"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                # Its own process group: $AFD_PACTL may be a wrapper script whose child
                # would otherwise outlive it and keep the pipe open.
                start_new_session=True,
                preexec_fn=_end_with_spawning_thread,
            )
        except FileNotFoundError:
            raise MissingDependency(
                "pactl was not found; install PulseAudio or PipeWire's pulse compatibility tools"
            )

    @staticmethod
    def end_subscription(process: subprocess.Popen) -> None:
        for signum in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, signum)
            except (ProcessLookupError, PermissionError):
                break
            try:
                process.wait(timeout=2.0)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
