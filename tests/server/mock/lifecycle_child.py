#!/usr/bin/env python3
"""Open a real afd.server tap in a child process and keep it alive until killed.

Used by tests/server/test_lifecycle.py to obtain an owner process that can be SIGKILLed, so
the journal is left behind exactly as after a crash.  The request is passed as JSON in
$AFD_CHILD_REQUEST; every AFD_* variable (mock pactl path, state file, runtime dir, sink name)
is inherited from the parent.  One JSON line is printed after open_tap returns:

    {"mode": ..., "source": ..., "sink_name": ..., "spec": [...], "channels": [...]}

The process then sleeps until it is killed; it never closes the tap.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback


def main() -> int:
    request_data = json.loads(os.environ["AFD_CHILD_REQUEST"])
    root = os.environ.get("AFD_CHILD_ROOT") or os.getcwd()
    if root not in sys.path:
        sys.path.insert(0, root)

    try:
        from afd.contracts import TapRequest
        from afd import server

        request = TapRequest(
            mode=request_data.get("mode", "isolate"),
            sink=request_data.get("sink"),
            selectors=tuple(request_data.get("selectors", ())),
            layout=request_data.get("layout"),
            rate=request_data.get("rate"),
            listen=bool(request_data.get("listen", True)),
            follow=bool(request_data.get("follow", False)),
            wait_s=float(request_data.get("wait_s", 0.0)),
        )
        tap = server.open_tap(request)
    except BaseException:
        traceback.print_exc()
        return 1

    print(json.dumps({
        "mode": tap.mode,
        "source": tap.source,
        "sink_name": tap.sink_name,
        "spec": [tap.spec.format, tap.spec.rate, tap.spec.channels],
        "channels": list(tap.channels),
    }), flush=True)
    time.sleep(3600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
