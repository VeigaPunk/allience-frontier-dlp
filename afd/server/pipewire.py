"""PipeWire facts and controls that the PulseAudio protocol does not carry.

PipeWire converts a stream to its target's channels inside the stream's own node, driven by
that node's `channelmix.*` properties; nothing on a sink influences it. Reading and switching
those properties, and reading the rates the graph may run at, needs PipeWire's own tools
(`pw-dump`, `pw-cli`, `pw-metadata`). They are optional: every function reports "unknown"
instead of failing when a tool is missing, so callers can degrade to a warning.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any, Dict, FrozenSet, Mapping, NamedTuple, Optional, Sequence

from afd.contracts import tool

_SETTING_RE = re.compile(r"key:'([^']*)' value:'([^']*)'")


class GraphRates(NamedTuple):
    default: int               # rate the graph runs at unless a stream makes it switch
    allowed: FrozenSet[int]    # rates the graph can run at without resampling a stream


class Upmix(NamedTuple):
    enabled: bool              # channelmix.upmix
    method: str                # channelmix.upmix-method: none | simple | psd
    fc_cutoff: float
    lfe_cutoff: float

    @property
    def synthesizes(self) -> bool:
        """Whether a stream narrower than its target gets channels it never had.

        With the switch on, front centre and LFE are derived whenever their cutoff is set,
        rear and side channels whenever a method is chosen.
        """
        return self.enabled and (
            self.method != "none" or self.fc_cutoff > 0.0 or self.lfe_cutoff > 0.0
        )


def _run(args: Sequence[str], timeout: float = 5.0) -> Optional[str]:
    try:
        completed = subprocess.run(
            list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if completed.returncode else completed.stdout


def tools_present() -> bool:
    """Whether the tools that read and switch a stream node are installed."""
    return all(shutil.which(tool(name)) is not None for name in ("pw-dump", "pw-cli"))


def graph_rates() -> Optional[GraphRates]:
    """Rates from the `settings` metadata, None when they cannot be read."""
    output = _run([tool("pw-metadata"), "-n", "settings", "0"])
    if output is None:
        return None
    settings = dict(_SETTING_RE.findall(output))
    try:
        default = int(settings["clock.rate"])
        forced = int(settings.get("clock.force-rate") or 0)
        allowed = {int(item) for item in re.findall(r"\d+", settings.get("clock.allowed-rates", ""))}
    except (KeyError, ValueError):
        return None
    if forced > 0:
        return GraphRates(forced, frozenset((forced,)))
    if default <= 0:
        return None
    return GraphRates(default, frozenset(allowed | {default}))


def upmix(node_id: str, serial: Optional[str] = None) -> Optional[Upmix]:
    """The effective upmix settings of a stream node, None when they cannot be read.

    Node ids are reused once a node is gone. `serial` (the node's `object.serial`, which never
    is) makes a node that took over the id of an ended stream read as unknown.
    """
    output = _run([tool("pw-dump"), node_id])
    if output is None:
        return None
    try:
        objects = json.loads(output)
    except ValueError:
        return None
    if not isinstance(objects, list):
        return None
    for item in objects:
        if not isinstance(item, dict) or str(item.get("id")) != node_id:
            continue
        info = item.get("info")
        if serial is not None:
            props = info.get("props") if isinstance(info, dict) else None
            if not isinstance(props, dict) or str(props.get("object.serial")) != serial:
                return None
        params = info.get("params") if isinstance(info, dict) else None
        props = params.get("Props") if isinstance(params, dict) else None
        for entry in props if isinstance(props, list) else ():
            flat = entry.get("params") if isinstance(entry, dict) else None
            if not isinstance(flat, list):
                continue
            values: Dict[Any, Any] = dict(zip(flat[0::2], flat[1::2]))
            if "channelmix.upmix" not in values:
                continue
            try:
                return Upmix(
                    bool(values["channelmix.upmix"]),
                    str(values.get("channelmix.upmix-method", "none")),
                    float(values.get("channelmix.fc-cutoff", 0.0)),
                    float(values.get("channelmix.lfe-cutoff", 0.0)),
                )
            except (TypeError, ValueError):
                return None
    return None


def declared_upmix(properties: Mapping[str, str]) -> Upmix:
    """The upmix settings a stream was created with, from its property list.

    Configuration and clients put `channelmix.*` into the stream's properties, which the
    pulse protocol lists; a stream without them runs on PipeWire's defaults, which
    synthesize nothing. A later change to the running node is not reflected here.
    """
    def number(key: str) -> float:
        try:
            return float(properties.get(key) or 0.0)
        except ValueError:
            return 0.0

    return Upmix(
        str(properties.get("channelmix.upmix", "true")).strip().lower() in ("true", "1"),
        str(properties.get("channelmix.upmix-method") or "none"),
        number("channelmix.fc-cutoff"),
        number("channelmix.lfe-cutoff"),
    )


def set_upmix(node_id: str, enabled: bool, serial: Optional[str] = None,
              timeout_s: float = 1.0) -> bool:
    """Switch a stream node's upmix and confirm the node reports the new value."""
    if upmix(node_id, serial) is None:
        return False
    param = '{ params = [ "channelmix.upmix" %s ] }' % ("true" if enabled else "false")
    if _run([tool("pw-cli"), "set-param", node_id, "Props", param]) is None:
        return False
    # The node applies the parameter in its own process; its reported value follows.
    deadline = time.monotonic() + timeout_s
    while True:
        current = upmix(node_id, serial)
        if current is not None and current.enabled == enabled:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.02, remaining))
