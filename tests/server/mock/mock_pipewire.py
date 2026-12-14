"""Stand-ins for the PipeWire tools afd.server uses besides pactl.

`pw-dump ID`, `pw-cli set-param ID Props {…}` and `pw-metadata -n settings 0` act on the same
$AFD_MOCK_STATE document as the mock pactl. A playback stream is a node whose id is its
`object.id` property and whose channel-mixer settings live in the stream's "channelmix" map.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Sequence

import mock_state as ms

_PARAM_RE = re.compile(r'"([^"]+)"\s+(true|false|"[^"]*"|-?[0-9.]+)')


def _state_path() -> str:
    path = os.environ.get("AFD_MOCK_STATE")
    if not path:
        print("mock PipeWire: AFD_MOCK_STATE is not set", file=sys.stderr)
        sys.exit(1)
    return path


def _node(state: Dict[str, Any], node_id: str) -> Optional[Dict[str, Any]]:
    for stream in state.get("sink_inputs", []):
        if str(stream.get("properties", {}).get("object.id")) == node_id:
            return stream
    return None


def pw_dump(argv: Sequence[str]) -> int:
    ms.slow_server()
    state = ms.read_state(_state_path())
    stream = _node(state, argv[0]) if argv else None
    objects: List[Dict[str, Any]] = []
    if stream is not None:
        flat: List[Any] = []
        for key, value in stream.get("channelmix", {}).items():
            flat.extend((key, value))
        objects.append({
            "id": int(argv[0]),
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": dict(stream.get("properties", {})),
                "params": {"Props": [{"volume": 1.0, "mute": False}, {"params": flat}]},
            },
        })
    print(json.dumps(objects))
    return 0


def pw_cli(argv: Sequence[str]) -> int:
    ms.slow_server()
    if len(argv) != 4 or argv[0] != "set-param" or argv[2] != "Props":
        print("Error: unsupported mock pw-cli command", file=sys.stderr)
        return 1
    with ms.state_transaction(_state_path()) as state:
        stream = _node(state, argv[1])
        if stream is None:
            print('Error: "set-param": unknown global %s' % argv[1], file=sys.stderr)
            return 1
        # A node may ignore a parameter it was sent; the caller has to read it back.
        if os.environ.get("AFD_MOCK_PW_CLI_INERT"):
            return 0
        # Evidence for tests of ordering: where the stream played and what the crash
        # journal held at the moment its mixer was switched.
        stream.setdefault("switched_on", []).append(ms.sink_name_of(state, stream))
        journal = os.path.join(os.environ.get("AFD_RUNTIME_DIR", ""), "tap.json")
        keep = os.environ.get("AFD_MOCK_JOURNAL_AT_SWITCH")
        if keep and os.path.isfile(journal):
            shutil.copyfile(journal, keep)
        for key, raw in _PARAM_RE.findall(argv[3]):
            if raw in ("true", "false"):
                value: Any = raw == "true"
            elif raw.startswith('"'):
                value = raw[1:-1]
            else:
                value = float(raw)
            stream.setdefault("channelmix", {})[key] = value
    return 0


def pw_metadata(argv: Sequence[str]) -> int:
    ms.slow_server()
    clock = ms.read_state(_state_path()).get("server", {}).get("clock")
    if not clock:
        print("mock PipeWire: no settings metadata", file=sys.stderr)
        return 1
    print('Found "settings" metadata 31')
    for key, value in (
        ("clock.rate", str(clock["rate"])),
        ("clock.allowed-rates", "[ %s ]" % " ".join(str(rate) for rate in clock["allowed"])),
        ("clock.force-rate", str(clock.get("force", 0))),
    ):
        print("update: id:0 key:'%s' value:'%s' type:''" % (key, value))
    return 0
