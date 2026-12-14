#!/usr/bin/env python3
"""Hermetic pactl stand-in for `pactl list short sources`.

``MOCK_PACTL_MODE`` is present, absent, error or disappear; disappear stops
listing the source after ``MOCK_PACTL_PRESENT_CALLS`` invocations.
"""
import json
import os
import sys


def _state_path(name):
    return os.path.join(os.environ["MOCK_STATE_DIR"], name)


def _append(name, value):
    with open(_state_path(name), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(value) + "\n")


def main():
    argv = sys.argv[1:]
    _append("pactl.argv.jsonl", argv)
    if argv[:3] != ["list", "short", "sources"]:
        sys.stderr.write("pactl mock: unsupported query %r\n" % (argv,))
        return 2
    counter = _state_path("pactl.calls")
    try:
        with open(counter, encoding="utf-8") as handle:
            calls = int(handle.read())
    except (OSError, ValueError):
        calls = 0
    calls += 1
    with open(counter, "w", encoding="utf-8") as handle:
        handle.write(str(calls))
    mode = os.environ.get("MOCK_PACTL_MODE", "present")
    if mode == "error":
        sys.stderr.write(os.environ.get("MOCK_PACTL_ERROR", "pactl mock: server unavailable") + "\n")
        return 1
    if mode == "absent":
        return 0
    present = True
    if mode == "disappear":
        present = calls <= int(os.environ.get("MOCK_PACTL_PRESENT_CALLS", "1"))
    if present:
        source = os.environ.get("MOCK_PACTL_SOURCE", "afd_sink.monitor")
        print("0\t%s\tPipeWire\ts16le 2ch 48000Hz\tIDLE" % (source,))
    return 0


if __name__ == "__main__":
    sys.exit(main())
