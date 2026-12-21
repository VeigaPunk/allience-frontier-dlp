#!/usr/bin/env python3
"""Decide whether a change to afd is an improvement: measure it against a reference revision.

    python3 tools/frontier.py --against main

Each round of improving afd ends here. The axes below are measured on the reference and on the
working tree, alternating between the two. A change is kept when at least one axis got better,
none got worse, and the files it writes hold the same bytes and the same manifest as before.
Committing it makes it the reference of the next round, so the bar only ever rises.

Exit status: 0 keep, 1 reject, 2 not measured, 3 no gain. It measures and never changes the
repository.
See docs/FRONTIER.md for the loop around it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "server" / "fixtures"
KEEP, REJECT, FAILED, NO_GAIN = 0, 1, 2, 3
# How likely two equal trees may be to look as different as the measurements do.
CHANCE = 0.005
MIN_ROUNDS = 5          # with fewer, no result is that unlikely


class Axis(NamedTuple):
    unit: str
    noise: float        # relative change that means nothing; 0 for a count
    meaning: str


# Lower is better on every axis.
AXES: Dict[str, Axis] = {
    "finish_wide": Axis("s", 0.15, "post-process a 7.1 system capture of a stereo program"),
    "finish_stereo": Axis("s", 0.15, "post-process a stereo capture"),
    "analyze": Axis("s", 0.15, "analyze a stereo file"),
    "startup": Axis("s", 0.20, "afd --version"),
    "queries": Axis("", 0.0, "pactl processes per listing of the playback streams"),
}


class Verdict(NamedTuple):
    status: int
    moves: Dict[str, str]       # axis -> better | worse | same; with "?" when it may be chance


Samples = Mapping[str, Sequence[float]]     # axis -> one measurement per round


def _chance(low: Sequence[float], high: Sequence[float]) -> float:
    """How often equal trees would put `low` this far below `high`: the exact rank-sum test.

    It uses only the order of the measurements, so it holds however wide or lopsided they
    spread on a busy machine.
    """
    inversions = sum((x > y) + (x == y) / 2 for x in low for y in high)
    # ways[k][u]: choices of k ranks for `low` with u inversions among the ranks seen so far
    ways = [[1] + [0] * (len(low) * len(high))] + [[0] * (len(low) * len(high) + 1) for _ in low]
    for seen in range(len(low) + len(high)):
        for taken in range(min(seen, len(low) - 1), -1, -1):
            above = seen - taken
            for count in range(len(ways[0]) - above):
                ways[taken + 1][count + above] += ways[taken][count]
    return sum(ways[-1][:math.ceil(inversions) + 1]) / sum(ways[-1])


def _move(before: Sequence[float], after: Sequence[float], noise: float) -> str:
    """An axis moved when the best and the median measurement say so and it is not chance.

    One lucky or disturbed run shifts either of them, rarely both. A run of them on a busy
    machine shifts both, but leaves the two sets of measurements mixed: that is a "?".
    """
    def moved(pick: Callable[[Sequence[float]], float]) -> str:
        was, now = pick(before), pick(after)
        return "better" if now < was * (1 - noise) else "worse" if now > was * (1 + noise) else "same"

    best, typical = moved(min), moved(statistics.median)
    if best != typical or best == "same":
        return "same"
    chance = _chance(after, before) if best == "better" else _chance(before, after)
    return best if chance <= CHANCE else best + "?"


def judge(before: Samples, after: Samples, same_output: bool = True, same_code: bool = False) -> Verdict:
    """Keep a change that improves an axis, harms none and leaves the output alone.

    Whatever is measured between two trees of the same code is noise.
    """
    if same_code:
        return Verdict(NO_GAIN, dict.fromkeys(AXES, "same"))
    moves = {name: _move(before[name], after[name], axis.noise) for name, axis in AXES.items()}
    found = set(moves.values())
    if not same_output or "worse" in found:
        return Verdict(REJECT, moves)
    return Verdict(KEEP if "better" in found and "worse?" not in found else NO_GAIN, moves)


# --- probes: run with PYTHONPATH set to the tree that is measured ----------------------------

_FINISH = """
import json, sys, time, warnings
from pathlib import Path
from afd.contracts import PostOptions
from afd.post import process
warnings.simplefilter("ignore")
begin = time.perf_counter()
process(Path(sys.argv[1]), Path(sys.argv[2]), PostOptions(fold=True), json.loads(sys.argv[3]))
print(json.dumps(time.perf_counter() - begin))
"""
# What the manifest is told about the capture, so that its sections of that name are compared too.
_CONTEXT = {"source": {"name": "frontier.monitor"}, "capture": {"backend": "synthesized"}}
_ANALYZE = """
import json, sys, time
from pathlib import Path
from afd.post import analyze
begin = time.perf_counter()
analyze(Path(sys.argv[1]))
print(json.dumps(time.perf_counter() - begin))
"""
_STREAMS = "from afd import server; server.list_streams()"
_PACTL = """#!%s
import os, sys
with open(os.environ["FRONTIER_CALLS"], "a") as calls:
    calls.write("call\\n")
names = {"info": "info", "sinks": "sinks", "sink-inputs": "streams-synthetic"}
with open(os.path.join(os.environ["FRONTIER_FIXTURES"], names[sys.argv[-1]] + ".json")) as answer:
    sys.stdout.write(answer.read())
"""


class Tree:
    """One checkout of afd under measurement."""

    def __init__(self, path: Path, work: Path) -> None:
        self.path = path
        self.work = work
        self.work.mkdir()
        self.environment = dict(os.environ, PYTHONPATH=str(path), PYTHONSAFEPATH="1",
                                AFD_RUNTIME_DIR=str(work / "run"), AFD_CONFIG=os.devnull)

    def python(self, *arguments: str, **environment: str) -> str:
        return subprocess.run(
            [sys.executable, *arguments], env=dict(self.environment, **environment),
            cwd=str(self.work), check=True, stdout=subprocess.PIPE, universal_newlines=True,
        ).stdout

    def finish(self, master: Path) -> Tuple[float, Dict[str, Any]]:
        """Seconds, and what was written: every manifest section and a digest of the audio file."""
        output = self.work / (master.stem + ".flac")
        seconds = json.loads(self.python("-c", _FINISH, str(master), str(output), json.dumps(_CONTEXT)))
        manifest = Path(str(output) + ".json")
        written = json.loads(manifest.read_text(encoding="utf-8"))
        # The one value that has to differ: the trees write to different directories.
        written["output"]["path"] = os.path.relpath(written["output"]["path"], str(self.work))
        written["audio file"] = hashlib.sha256(output.read_bytes()).hexdigest()
        output.unlink()
        manifest.unlink()
        return seconds, written

    def analyze(self, path: Path) -> float:
        return json.loads(self.python("-c", _ANALYZE, str(path)))

    def startup(self) -> float:
        begin = time.perf_counter()
        for _ in range(5):
            self.python("-m", "afd", "--version")
        return (time.perf_counter() - begin) / 5

    def queries(self) -> int:
        pactl, calls = self.work / "pactl", self.work / "calls"
        pactl.write_text(_PACTL % sys.executable, encoding="utf-8")
        pactl.chmod(0o700)
        calls.write_text("", encoding="utf-8")
        self.python("-c", _STREAMS, AFD_PACTL=str(pactl), FRONTIER_CALLS=str(calls),
                    FRONTIER_FIXTURES=str(FIXTURES))
        return len(calls.read_text(encoding="utf-8").splitlines())


def _masters(directory: Path, seconds: int) -> Tuple[Path, Path]:
    """A 7.1 master that holds a stereo program, and a stereo one, both with silent ends."""
    sys.path.insert(0, str(ROOT))
    from afd.capture import _caf
    from afd.formats import layout_channels

    program = ("anoisesrc=r=48000:a=0.3:d=%d:seed=1[l];anoisesrc=r=48000:c=pink:a=0.2:d=%d:seed=2[r];"
               "[l][r]join=inputs=2:channel_layout=stereo,adelay=1000:all=1,apad=pad_dur=1" % (seconds, seconds))
    masters = []
    for layout, widen in (("7.1", ",pan=7.1|c0=c0|c1=c1"), ("stereo", "")):
        path = directory / ("master-%s.caf" % layout.replace(".", ""))
        with path.open("wb") as stream:
            stream.write(_caf.header("float32le", 48000, layout_channels(layout)))
            stream.flush()
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-filter_complex", program + widen,
                            "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"], stdout=stream, check=True)
        _caf.finalize(path)
        masters.append(path)
    return masters[0], masters[1]


def _checkout(revision: str, directory: Path) -> Path:
    """The files of a revision, without a worktree the repository would have to know about."""
    directory.mkdir()
    archive = directory.with_suffix(".tar")
    subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(archive), revision, "afd"], check=True)
    with tarfile.open(str(archive)) as files:
        files.extractall(str(directory))
    archive.unlink()
    return directory


def _source(tree: Path) -> Dict[str, bytes]:
    """Every file of the package in `tree`, without what running it leaves behind."""
    package = tree / "afd"
    return {str(path.relative_to(package)): path.read_bytes() for path in package.rglob("*")
            if path.is_file() and path.parent.name != "__pycache__"}


class Measured(NamedTuple):
    before: Samples             # the reference
    after: Samples              # the working tree
    changed: List[str]          # parts of the output that differ: manifest sections, "audio file"
    same_code: bool


def measure(revision: str, seconds: int, rounds: int) -> Measured:
    with tempfile.TemporaryDirectory(prefix="afd-frontier-") as name:
        work = Path(name)
        reference = _checkout(revision, work / "reference")
        same_code = _source(reference) == _source(ROOT)
        wide, stereo = _masters(work, seconds)
        trees = (Tree(reference, work / "before"), Tree(ROOT, work / "after"))
        samples: Tuple[Dict[str, List[float]], ...] = tuple({axis: [] for axis in AXES} for _ in trees)
        written: List[Dict[str, Any]] = [{}, {}]
        changed: Set[str] = set()

        def finish(master: Path) -> Callable[[int], float]:
            def probe(side: int) -> float:
                taken, written[side] = trees[side].finish(master)
                return taken
            return probe

        probes: Dict[str, Callable[[int], float]] = {
            "finish_wide": finish(wide),
            "finish_stereo": finish(stereo),
            "analyze": lambda side: trees[side].analyze(stereo),
            "startup": lambda side: trees[side].startup(),
            "queries": lambda side: trees[side].queries(),
        }
        for number in range(rounds):
            for axis, probe in probes.items():
                # The two trees run right after each other and take turns in going first, so a
                # drift of the machine favours neither.
                for side in ((0, 1), (1, 0))[number % 2]:
                    samples[side][axis].append(probe(side))
                before, after = written
                changed.update(part for part in set(before) | set(after)
                               if part not in before or part not in after or before[part] != after[part])
        return Measured(samples[0], samples[1], sorted(changed), same_code)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the working tree with a revision, axis by axis.", allow_abbrev=False)
    parser.add_argument("--against", default="main", metavar="REV", help="reference revision (default: main)")
    parser.add_argument("--seconds", type=int, default=60, help="length of the synthesized captures (default: 60)")
    parser.add_argument("--rounds", type=int, default=5, help="measurements per tree, at least %d (default: 5)" % MIN_ROUNDS)
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    if args.rounds < MIN_ROUNDS:
        parser.error("--rounds must be at least %d to tell a change from noise" % MIN_ROUNDS)

    try:
        before, after, changed, same_code = measure(args.against, args.seconds, args.rounds)
    except (OSError, subprocess.CalledProcessError) as exc:
        print("frontier: not measured: %s" % exc, file=sys.stderr)
        return FAILED
    if same_code and changed:
        print("frontier: the same code wrote different output twice: %s" % ", ".join(changed), file=sys.stderr)
        return FAILED
    same_output = not changed
    verdict = judge(before, after, same_output, same_code)
    word = {KEEP: "keep", REJECT: "reject", NO_GAIN: "no gain"}[verdict.status]
    if args.json:
        document: Dict[str, Any] = {"against": args.against, "before": before, "after": after,
                                    "changed": changed, "moves": verdict.moves, "same_code": same_code,
                                    "same_output": same_output, "verdict": word}
        print(json.dumps(document, sort_keys=True))
        return verdict.status
    print("%-14s %10s %10s  %-7s %s" % ("axis", args.against[:10], "now", "", "what it is"))
    for name, axis in AXES.items():
        form = "%.3f" + axis.unit if axis.unit else "%.0f"
        print("%-14s %10s %10s  %-7s %s" % (
            name, form % min(before[name]), form % min(after[name]), verdict.moves[name], axis.meaning))
    print("output:        %s" % ("identical" if same_output else "DIFFERENT (%s)" % ", ".join(changed)))
    if same_code:
        print("code:          identical, so every difference above is noise")
    print("verdict:       %s" % word)
    return verdict.status


if __name__ == "__main__":
    raise SystemExit(main())
