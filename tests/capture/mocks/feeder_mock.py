#!/usr/bin/env python3
"""A parec stand-in that delivers a prepared raw PCM file, for tests that run the real ffmpeg.

``FEED_FILE`` is written to standard output, at ``FEED_BYTES_PER_SECOND`` when that is set and
as fast as the pipe takes it otherwise. Digital silence follows it for as long as the feeder
runs, as it does on the monitor of a sink nothing plays into.
"""
import os
import signal
import sys
import time


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    pace = float(os.environ.get("FEED_BYTES_PER_SECOND", "0") or 0)
    chunk = int(os.environ.get("FEED_CHUNK_BYTES", "65536"))
    started = time.monotonic()
    sent = 0
    try:
        with open(os.environ["FEED_FILE"], "rb") as source:
            while True:
                data = source.read(chunk) or b"\x00" * chunk
                os.write(1, data)
                sent += len(data)
                if pace:
                    time.sleep(max(0.0, started + sent / pace - time.monotonic()))
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
