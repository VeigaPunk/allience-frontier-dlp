#!/usr/bin/env python3
"""Hermetic parec / pw-record stand-in; the basename selects the state file names.

It records its pid, argv and environment, prints ``MOCK_PRODUCER_LINES`` and streams raw PCM
until SIGTERM. ``MOCK_PRODUCER_MODE``: ``die`` exits by itself with an error, ``end`` exits
cleanly after ``MOCK_PRODUCER_DELAY`` seconds, ``stubborn`` ignores SIGTERM.
"""
import json
import os
import signal
import sys
import time


def _state_path(name):
    return os.path.join(os.environ["MOCK_STATE_DIR"], name)


def _write(name, value):
    # Renamed into place: a test polls for these files and must never read half of one.
    path = _state_path(name)
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(value, handle)
    os.replace(path + ".tmp", path)


def _emit(text):
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _lines(name):
    raw = os.environ.get(name)
    return json.loads(raw) if raw else []


def main():
    kind = os.path.basename(sys.argv[0])
    if "--help" in sys.argv:
        print("%s [options] [<file>|-]" % kind)
        if os.environ.get("MOCK_PW_RECORD_RAW", "1") != "0":
            print("  -a, --raw                             RAW mode")
        return 0
    _write(kind + ".argv.json", sys.argv)
    _write(kind + ".pid", os.getpid())
    _write(kind + ".env.json", {"PULSE_PROP": os.environ.get("PULSE_PROP")})
    mode = os.environ.get("MOCK_PRODUCER_MODE", "normal")

    def on_signal(signum, _frame):
        _write(kind + ".state.json", "term")
        if mode != "stubborn":
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_signal)
    for line in _lines("MOCK_PRODUCER_LINES"):
        _emit(line)
    _write(kind + ".state.json", "running")
    deadline = None
    if mode in ("die", "end"):
        deadline = time.monotonic() + float(os.environ.get("MOCK_PRODUCER_DELAY", "0.1"))
    late = _lines("MOCK_PRODUCER_LATE_LINES")
    late_at = time.monotonic() + float(os.environ.get("MOCK_PRODUCER_LATE_DELAY", "0.2"))
    chunk = b"\x00" * 1920
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                for line in _lines("MOCK_PRODUCER_ERROR_LINES"):
                    _emit(line)
                return 1 if mode == "die" else 0
            if late and time.monotonic() >= late_at:
                for line in late:
                    _emit(line)
                late = []
            os.write(1, chunk)
            time.sleep(0.01)
    except (BrokenPipeError, OSError):
        _write(kind + ".state.json", "pipe-closed")
        _emit("write() failed: Broken pipe")
        return 1


if __name__ == "__main__":
    sys.exit(main())
