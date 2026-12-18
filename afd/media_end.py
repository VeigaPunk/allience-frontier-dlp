"""Decide when a target media surface has ended or was replaced.

The parser is a pure ordered reducer: it has no clocks and no I/O. Callers pass
one observation sample plus an explicit monotonic ``now``. The JSONL adapter at
the bottom of this module reads the clock once per line, writes one decision and
flushes it.

Samples look like::

    {
      "obs_id": "stable unique id",
      "seq": 1,
      "surface": {
        "id": "stable media id or null",
        "paused": false,
        "ended": false,
        "events": [{"type": "playing", "id": "media id or null"}]
      },
      "endpoint": {"source": "stable media endpoint identity or null"}
    }

Decision rules
--------------
* Replayed ``obs_id`` values are no-ops; non-increasing ``seq`` values are
  ignored. Arrival order is otherwise preserved.
* The target is armed only after a target ``playing`` event or an actively
  playing snapshot (``paused`` false and ``ended`` false). An ended state seen
  before that point is startup noise and is ignored.
* The first non-empty target surface id and the first non-empty endpoint source
  are pinned as baselines. A changed known identity starts a candidate that
  must persist, unchanged, for ``confirm_s`` seconds before the parser stops
  with ``endpoint-changed``. A missing identity or a return to baseline cancels
  that candidate; a different identity restarts its confirmation window.
  Domain endpoint identities, not remote addresses, are expected here.
* An ended event or ended snapshot starts a program-ended candidate after
  arming. It must persist for ``confirm_s`` seconds; a target ``playing`` event
  or an actively playing snapshot cancels it. ``pause``/``play`` events, paused
  non-ended snapshots and unknown event types are inert: they neither start nor
  cancel a candidate. Endpoint data is not needed to confirm an ended surface.
* If both candidates become ready on the same sample, ``endpoint-changed``
  wins. The first terminal decision is latched and later observations cannot
  undo it.
* Events are reduced in order and the snapshot is applied last: the snapshot is
  the current state at observation time, so it can cancel an earlier event in
  the same sample.

Malformed samples raise :class:`SampleError` instead of being guessed at.
Fail-open behaviour (retrying, falling back to silence) belongs to the caller.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_CONFIRM_S = 1.0


class SampleError(ValueError):
    """An observation sample does not match the media observation contract."""


@dataclass(frozen=True)
class _Event:
    kind: str
    media_id: Optional[str]


@dataclass(frozen=True)
class _Sample:
    obs_id: str
    seq: int
    surface_id: Optional[str]
    paused: bool
    ended: bool
    events: Tuple[_Event, ...]
    endpoint_source: Optional[str]


@dataclass(frozen=True)
class _Change:
    identity: str
    since: float


def _identity(value: Any, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise SampleError("%s must be a non-empty string or null" % field)
    return value


def _parse_sample(raw: Any) -> _Sample:
    if not isinstance(raw, Mapping):
        raise SampleError("sample must be a JSON object")

    obs_id = raw.get("obs_id")
    if not isinstance(obs_id, str) or not obs_id.strip():
        raise SampleError("obs_id must be a non-empty string")

    seq = raw.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        raise SampleError("seq must be an integer")

    surface = raw.get("surface")
    if not isinstance(surface, Mapping):
        raise SampleError("surface must be an object")

    if "id" not in surface:
        raise SampleError("surface.id is required")
    surface_id = _identity(surface["id"], "surface.id")

    if "paused" not in surface:
        raise SampleError("surface.paused must be a boolean")
    paused = surface["paused"]
    if not isinstance(paused, bool):
        raise SampleError("surface.paused must be a boolean")

    if "ended" not in surface:
        raise SampleError("surface.ended must be a boolean")
    ended = surface["ended"]
    if not isinstance(ended, bool):
        raise SampleError("surface.ended must be a boolean")

    raw_events = surface.get("events")
    if not isinstance(raw_events, list):
        raise SampleError("surface.events must be a list")
    events: List[_Event] = []
    for index, raw_event in enumerate(raw_events):
        field = "surface.events[%d]" % index
        if not isinstance(raw_event, Mapping):
            raise SampleError("%s must be an object" % field)
        kind = raw_event.get("type")
        if not isinstance(kind, str) or not kind:
            raise SampleError("%s.type must be a non-empty string" % field)
        media_id = _identity(raw_event.get("id"), "%s.id" % field)
        # Unknown event types are carried through and ignored by the reducer:
        # raw DOM/media noise must never terminate the capture.
        events.append(_Event(kind, media_id))

    endpoint = raw.get("endpoint")
    if endpoint is None:
        endpoint_source = None
    else:
        if not isinstance(endpoint, Mapping):
            raise SampleError("endpoint must be an object or null")
        endpoint_source = _identity(endpoint.get("source"), "endpoint.source")

    return _Sample(
        obs_id=obs_id,
        seq=seq,
        surface_id=surface_id,
        paused=paused,
        ended=ended,
        events=tuple(events),
        endpoint_source=endpoint_source,
    )


class MediaEndParser:
    """Ordered, latched reducer for media-end observations."""

    def __init__(self, confirm_s: float = DEFAULT_CONFIRM_S) -> None:
        if isinstance(confirm_s, bool) or not isinstance(confirm_s, (int, float)):
            raise ValueError("confirm_s must be a positive finite number")
        confirm_s = float(confirm_s)
        if not math.isfinite(confirm_s) or confirm_s <= 0.0:
            raise ValueError("confirm_s must be a positive finite number")
        self.confirm_s = confirm_s

        self._seen_obs: Set[str] = set()
        self._max_seq: Optional[int] = None
        self._armed = False
        self._surface_baseline: Optional[str] = None
        self._endpoint_baseline: Optional[str] = None
        self._surface_change: Optional[_Change] = None
        self._endpoint_change: Optional[_Change] = None
        self._ended_since: Optional[float] = None
        self._decision: Optional[Dict[str, Any]] = None

    def observe(
        self, sample: Mapping[str, Any], now: float
    ) -> Optional[Dict[str, Any]]:
        """Reduce one sample observed at monotonic time ``now``.

        Returns a terminal decision exactly once, or ``None``. Raises
        :class:`SampleError` for a sample that violates the input contract.
        """
        if (
            isinstance(now, bool)
            or not isinstance(now, (int, float))
            or not math.isfinite(now)
        ):
            raise ValueError("now must be a finite number")
        now = float(now)
        parsed = _parse_sample(sample)

        if self._decision is not None:
            return None
        if parsed.obs_id in self._seen_obs:
            return None
        # A stale observation still proves that this id was delivered, so mark
        # it seen; it must not be processed later under a larger seq.
        self._seen_obs.add(parsed.obs_id)
        if self._max_seq is not None and parsed.seq <= self._max_seq:
            return None
        self._max_seq = parsed.seq

        # Baselines are the first non-empty identities ever observed. A later
        # non-empty id can therefore only be a change, never a new baseline.
        if self._surface_baseline is None and parsed.surface_id is not None:
            self._surface_baseline = parsed.surface_id
        if self._endpoint_baseline is None and parsed.endpoint_source is not None:
            self._endpoint_baseline = parsed.endpoint_source

        for event in parsed.events:
            if not self._is_target_event(event):
                continue
            if event.kind == "playing":
                self._armed = True
                self._ended_since = None
            elif event.kind == "ended" and self._armed:
                self._mark_ended(now)

        # The snapshot is the state at observation time and is applied last.
        if parsed.ended:
            if self._armed:
                self._mark_ended(now)
        elif not parsed.paused:
            # Actively playing: cancel a pending ended candidate and arm.
            self._armed = True
            self._ended_since = None
        # A paused, non-ended snapshot is neutral. Pause/play alone must not
        # cancel a pending target-ended candidate (for example while a
        # controller is cancelling autoplay).

        if self._armed:
            self._surface_change = self._advance_change(
                self._surface_change, self._surface_baseline, parsed.surface_id, now
            )
            self._endpoint_change = self._advance_change(
                self._endpoint_change,
                self._endpoint_baseline,
                parsed.endpoint_source,
                now,
            )

        surface_ready = (
            self._surface_change is not None
            and now - self._surface_change.since >= self.confirm_s
        )
        endpoint_ready = (
            self._endpoint_change is not None
            and now - self._endpoint_change.since >= self.confirm_s
        )
        ended_ready = (
            self._ended_since is not None
            and now - self._ended_since >= self.confirm_s
        )

        if surface_ready or endpoint_ready:
            decision = self._endpoint_decision(
                parsed, surface_ready=surface_ready, endpoint_ready=endpoint_ready
            )
        elif ended_ready:
            decision = {
                "action": "stop",
                "reason": "program-ended",
                "media_id": self._surface_baseline,
                "obs_id": parsed.obs_id,
            }
        else:
            return None

        self._decision = decision
        return dict(decision)

    def _is_target_event(self, event: _Event) -> bool:
        if event.media_id is None:
            return True
        # Until an identity is pinned every event on this surface is target
        # evidence. Afterwards ignore events that belong to an older medium
        # (late ended events are the important case).
        return (
            self._surface_baseline is None
            or event.media_id == self._surface_baseline
        )

    def _mark_ended(self, now: float) -> None:
        if self._ended_since is None:
            self._ended_since = now

    @staticmethod
    def _advance_change(
        change: Optional[_Change],
        baseline: Optional[str],
        current: Optional[str],
        now: float,
    ) -> Optional[_Change]:
        if baseline is None or current is None or current == baseline:
            return None
        if change is None or change.identity != current:
            return _Change(current, now)
        return change

    def _endpoint_decision(
        self, sample: _Sample, surface_ready: bool, endpoint_ready: bool
    ) -> Dict[str, Any]:
        surface_change = self._surface_change
        endpoint_change = self._endpoint_change
        decision: Dict[str, Any] = {
            "action": "stop",
            "reason": "endpoint-changed",
            "obs_id": sample.obs_id,
        }
        if surface_ready and endpoint_ready:
            assert surface_change is not None and endpoint_change is not None
            decision.update(
                {
                    "change": "surface+endpoint",
                    "baseline": self._surface_baseline,
                    "new": surface_change.identity,
                    "endpoint_baseline": self._endpoint_baseline,
                    "endpoint_new": endpoint_change.identity,
                }
            )
        elif surface_ready:
            assert surface_change is not None
            decision.update(
                {
                    "change": "surface",
                    "baseline": self._surface_baseline,
                    "new": surface_change.identity,
                }
            )
        else:
            assert endpoint_change is not None
            decision.update(
                {
                    "change": "endpoint",
                    "baseline": self._endpoint_baseline,
                    "new": endpoint_change.identity,
                }
            )
        return decision


def _emit(payload: Dict[str, Any]) -> None:
    sys.stdout.write(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    sys.stdout.flush()


def _positive_seconds(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be a positive finite number")
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return value


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m afd.media_end",
        description="Read media observations as JSONL and stop on media end.",
    )
    parser.add_argument(
        "--confirm-s",
        type=_positive_seconds,
        default=DEFAULT_CONFIRM_S,
        metavar="SECONDS",
        help="how long a terminal condition must persist (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    reducer = MediaEndParser(confirm_s=args.confirm_s)
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            sample = json.loads(text)
        except json.JSONDecodeError as exc:
            _emit({"action": "error", "error": "invalid JSON: %s" % exc})
            continue
        try:
            decision = reducer.observe(sample, time.monotonic())
        except SampleError as exc:
            _emit({"action": "error", "error": str(exc)})
            continue
        if decision is not None:
            _emit(decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
