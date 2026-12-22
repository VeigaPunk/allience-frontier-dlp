"""Shared fixtures for the hermetic capture tests.

Every test gets its own scratch directory, a private copy of the mock executables and an
environment whose ``AFD_*`` variables point at them. Nothing here touches an audio server.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import tempfile
import time
from pathlib import Path
from unittest import mock

from afd.capture import _toolchain
from afd.contracts import CaptureRequest, SampleSpec
from afd.formats import waveex_pulse_map
from tests.scratch import scratch_root as shared_scratch_root

MOCK_DIR = Path(__file__).resolve().parent / "mocks"

# The default map of libpulse 17, where eight channels end in the side pair.
LIBPULSE_17_EIGHT = (
    "front-left", "front-right", "front-center", "lfe",
    "rear-left", "rear-right", "side-left", "side-right",
)

_CAF_LABELS = {
    "FL": 1, "FR": 2, "FC": 3, "LFE": 4, "BL": 5, "BR": 6,
    "FLC": 7, "FRC": 8, "BC": 9, "SL": 10, "SR": 11, "TC": 12,
    "TFL": 13, "TFC": 14, "TFR": 15, "TBL": 16, "TBC": 17, "TBR": 18,
}


def scratch_root() -> Path:
    """The capture tests' private directory for their temporary files."""
    return shared_scratch_root("capture-tests")


def scratch_dir(case, prefix: str = "afd-capture-") -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(scratch_root())))
    case.addCleanup(shutil.rmtree, str(path), True)
    return path


def steady_frames(count: int = 10, samples: int = 4800, peak: float = -20.0):
    """`count` consecutive meter frames of `samples` samples each, all at `peak` dBFS."""
    return [{"pts": index * samples, "peak": peak, "samples": samples} for index in range(count)]


def fake_libpulse(case, default_map=waveex_pulse_map) -> None:
    """Replace the libpulse lookup, so a test does not depend on the host's libpulse."""
    patcher = mock.patch.object(_toolchain, "pulse_default_map", default_map)
    patcher.start()
    case.addCleanup(patcher.stop)


class Tools:
    """A private set of mock tools plus the state directory they report to."""

    def __init__(self, case, **environment):
        self.case = case
        self.root = scratch_dir(case)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.ffmpeg = self._copy("ffmpeg_mock.py", "ffmpeg")
        self.parec = self._copy("producer_mock.py", "parec")
        self.pw_record = self._copy("producer_mock.py", "pw-record")
        self.pactl = self._copy("pactl_mock.py", "pactl")
        self.env = {
            "AFD_FFMPEG": str(self.ffmpeg),
            "AFD_FFPROBE": "ffprobe-mock",
            "AFD_PAREC": str(self.parec),
            "AFD_PW_RECORD": str(self.pw_record),
            "AFD_PACTL": str(self.pactl),
            "MOCK_STATE_DIR": str(self.state_dir),
            "MOCK_FFMPEG_FRAMES": json.dumps(steady_frames()),
            "MOCK_PACTL_SOURCE": "afd_sink.monitor",
            "MOCK_PACTL_MODE": "present",
        }
        self.env.update({key: str(value) for key, value in environment.items()})

    def _copy(self, source: str, name: str) -> Path:
        target = self.bin / name
        shutil.copyfile(str(MOCK_DIR / source), str(target))
        os.chmod(str(target), 0o755)
        return target

    def activate(self) -> None:
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.case.addCleanup(patcher.stop)
        os.environ.pop("PULSE_PROP", None)
        fake_libpulse(self.case)

    def set(self, key: str, value) -> None:
        os.environ[key] = value if isinstance(value, str) else json.dumps(value)

    def unset(self, *keys: str) -> None:
        for key in keys:
            os.environ.pop(key, None)

    def master(self) -> Path:
        return self.root / "master.caf"

    def json(self, name: str):
        path = self.state_dir / name
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def jsonl(self, name: str):
        path = self.state_dir / name
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def record_argv(self):
        return self.json("ffmpeg.record.json")

    def recording(self) -> bool:
        """The mock recorder has delivered its frames and its producer, if any, is streaming."""
        argv = self.record_argv()
        if argv is None or self.json("ffmpeg.ready.json") is None:
            return False
        return "pipe:0" not in argv or any(
            self.json(name + ".state.json") for name in ("parec", "pw-record"))

    def signals(self):
        return self.jsonl("ffmpeg.signals.jsonl")

    def assert_dead(self, name: str, timeout: float = 1.0) -> None:
        """The mock that wrote `<name>.pid` was started, has exited and was reaped."""
        pid = self.json(name + ".pid")
        if pid is None:
            self.case.fail("%s never started" % name)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not Path("/proc/%d" % pid).exists():
                return
            time.sleep(0.01)
        self.case.fail("%s process %s is still there" % (name, pid))


def request_for(tools: Tools, **overrides) -> CaptureRequest:
    channels = tuple(overrides.pop("channels", ("FL", "FR")))
    spec = SampleSpec(
        format=overrides.pop("format", "s16le"),
        rate=int(overrides.pop("rate", 48000)),
        channels=len(channels),
    )
    return CaptureRequest(
        source=overrides.pop("source", "afd_sink.monitor"),
        spec=spec,
        channels=channels,
        master_path=Path(overrides.pop("master", tools.master())),
        **overrides
    )


def option(argv, name: str) -> str:
    """The value following the first `name` in an argument vector."""
    argv = list(argv)
    return argv[argv.index(name) + 1]


def long_option(argv, name: str) -> str:
    """The value of a `--name=value` argument."""
    prefix = name + "="
    values = [arg[len(prefix):] for arg in argv if arg.startswith(prefix)]
    if len(values) != 1:
        raise AssertionError("%s given %d times in %r" % (name, len(values), list(argv)))
    return values[0]


class Caf:
    """A CAF file parsed independently of the code under test."""

    def __init__(self, path) -> None:
        raw = Path(path).read_bytes()
        if raw[:8] != b"caff\x00\x01\x00\x00":
            raise AssertionError("not a CAF file: %r" % (path,))
        self.chunks = {}
        self.order = []
        offset = 8
        while offset + 12 <= len(raw):
            name, size = struct.unpack(">4sq", raw[offset:offset + 12])
            key = name.decode("ascii")
            self.order.append(key)
            if key == "data":
                self.data_size = size
                self.edit_count = struct.unpack(">I", raw[offset + 12:offset + 16])[0]
                self.samples = raw[offset + 16:]
                break
            self.chunks[key] = raw[offset + 12:offset + 12 + size]
            offset += 12 + size
        desc = self.chunks["desc"]
        self.rate = struct.unpack(">d", desc[:8])[0]
        self.format_id = desc[8:12]
        (self.flags, self.bytes_per_frame, self.frames_per_packet,
         self.channel_count, self.bits) = struct.unpack(">IIIII", desc[12:32])
        chan = self.chunks["chan"]
        self.layout_tag, self.bitmap, count = struct.unpack(">III", chan[:12])
        self.labels = [
            struct.unpack(">I", chan[12 + 20 * index:16 + 20 * index])[0] for index in range(count)
        ]
        self.chan_size = len(chan)

    @property
    def frames(self) -> int:
        return len(self.samples) // self.bytes_per_frame

    def channels(self):
        """Channel names in file order, from the bitmap or the descriptions."""
        names = {label: name for name, label in _CAF_LABELS.items()}
        if self.layout_tag == 0x10000:
            return tuple(names[bit + 1] for bit in range(18) if self.bitmap >> bit & 1)
        return tuple(names[label] for label in self.labels)
