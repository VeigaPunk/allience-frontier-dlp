#!/usr/bin/env python3
"""Hermetic stand-in for ffmpeg, driven entirely by environment variables.

Probe queries answer from ``MOCK_FFMPEG_*``. As a recorder it appends raw PCM frames to its
standard output (the master), prints the meter lines the real filter graph prints, and then
holds until it is signalled, its input ends or ``-t`` elapses. Every invocation is recorded
under ``$MOCK_STATE_DIR`` so tests can assert what was really spawned.
"""
import json
import os
import select
import signal
import sys
import time

_SAMPLE_BYTES = {"s8": 1, "s16le": 2, "s24le": 3, "s32le": 4, "f32le": 4}


def _state_path(name):
    return os.path.join(os.environ["MOCK_STATE_DIR"], name)


def _write(name, value):
    # Renamed into place: a test polls for these files and must never read half of one.
    path = _state_path(name)
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(value, handle)
    os.replace(path + ".tmp", path)


def _append(name, value):
    with open(_state_path(name), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(value) + "\n")


def _emit(text, stream=None):
    stream = stream or sys.stderr
    stream.write(text + "\n")
    stream.flush()


def _json_env(name):
    raw = os.environ.get(name)
    return json.loads(raw) if raw else []


def _probe(argv):
    if "-version" in argv:
        text = os.environ.get("MOCK_FFMPEG_VERSION_TEXT")
        if text is None:
            text = "ffmpeg version %s Copyright (c) 2000-2024 the FFmpeg developers" % (
                os.environ.get("MOCK_FFMPEG_VERSION", "6.1.1-afd-mock"),
            )
        _emit(text, sys.stdout)
        return 0
    if "-formats" in argv:
        exit_code = int(os.environ.get("MOCK_FFMPEG_FORMATS_EXIT", "0"))
        if exit_code:
            _emit(os.environ.get("MOCK_FFMPEG_FORMATS_ERROR", "mock: formats unavailable"))
            return exit_code
        _emit("File formats:", sys.stdout)
        _emit(" D. = Demuxing supported", sys.stdout)
        _emit(" --", sys.stdout)
        _emit(" DE alsa            ALSA audio output", sys.stdout)
        if os.environ.get("MOCK_FFMPEG_PULSE", "1") != "0":
            _emit(os.environ.get("MOCK_FFMPEG_PULSE_LINE", " DE pulse           Pulse audio output"),
                  sys.stdout)
        _emit("  E pulse_like      A muxer that only resembles the device", sys.stdout)
        _emit(" DE wav             WAV / WAVE (Waveform Audio)", sys.stdout)
        return 0
    raise SystemExit("mock ffmpeg: unexpected invocation %r" % (argv,))


def _frame_bytes(argv):
    if "-ac" in argv:
        channels = int(argv[argv.index("-ac") + 1])
    else:
        channels = int(argv[argv.index("-channels") + 1])
    raw_format = argv[argv.index("pipe:1") - 3]
    return channels * _SAMPLE_BYTES[raw_format]


def _record(argv):
    _write("ffmpeg.record.json", argv)
    _write("ffmpeg.pid", os.getpid())
    _write("ffmpeg.env.json", {"PULSE_PROP": os.environ.get("PULSE_PROP")})
    mode = os.environ.get("MOCK_FFMPEG_RECORD_MODE", "hold")
    stubborn = os.environ.get("MOCK_FFMPEG_STUBBORN") == "1"

    def on_signal(signum, _frame):
        _append("ffmpeg.signals.jsonl", signum)
        if not stubborn:
            raise SystemExit(int(os.environ.get("MOCK_FFMPEG_SIGNAL_EXIT", "255")))

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    if mode == "die":
        for line in _json_env("MOCK_FFMPEG_ERROR_LINES"):
            _emit(line)
        return int(os.environ.get("MOCK_FFMPEG_RECORD_EXIT", "1"))

    for line in _json_env("MOCK_FFMPEG_EXTRA_LINES"):
        _emit(line)
    frame_bytes = _frame_bytes(argv)
    interval = float(os.environ.get("MOCK_FFMPEG_FRAME_INTERVAL", "0") or 0)
    for number, frame in enumerate(_json_env("MOCK_FFMPEG_FRAMES")):
        if frame.get("wait"):
            time.sleep(frame["wait"])
        elif interval:
            time.sleep(interval)
        os.write(1, bytes([number % 251 + 1]) * (frame_bytes * int(frame["samples"])))
        _emit("frame:%d    pts:%s    pts_time:%s" % (
            number, frame["pts"], frame["pts"] / 48000.0))
        _emit("lavfi.astats.Overall.Peak_level=%s" % (frame["peak"],))
        _emit("lavfi.astats.Overall.Number_of_samples=%s" % (frame["samples"],))
    tail = os.environ.get("MOCK_FFMPEG_PARTIAL_FRAME_BYTES")
    if tail:
        os.write(1, b"\x7f" * int(tail))
    _write("ffmpeg.ready.json", True)

    if mode == "exit":
        for line in _json_env("MOCK_FFMPEG_ERROR_LINES"):
            _emit(line)
        return int(os.environ.get("MOCK_FFMPEG_RECORD_EXIT", "0"))

    limit = None
    if "-t" in argv and os.environ.get("MOCK_FFMPEG_IGNORE_DURATION") != "1":
        limit = time.monotonic() + float(argv[argv.index("-t") + 1])
    reads_pipe = "pipe:0" in argv
    while True:
        if limit is not None and time.monotonic() >= limit:
            return 0
        if not reads_pipe or stubborn:
            time.sleep(0.02)
            continue
        ready, _, _ = select.select([0], [], [], 0.02)
        if ready and not os.read(0, 65536):
            _write("ffmpeg.input.json", "eof")
            time.sleep(float(os.environ.get("MOCK_FFMPEG_EOF_GRACE", "0") or 0))
            return 0


def main():
    argv = sys.argv
    _append("ffmpeg.argv.jsonl", argv)
    try:
        if "-filter_complex" in argv:
            return _record(argv)
        return _probe(argv)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
