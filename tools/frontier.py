#!/usr/bin/env python3
"""Decide whether a change to afd is an improvement: measure it against a reference revision.

    python3 tools/frontier.py --against main

Each round of improving afd ends here. The axes below are measured on the reference and on the
working tree, alternating between the two. A change is kept when at least one axis got better,
none got worse, and the files it writes hold the same bytes and the same analysis as before.
Committing it makes it the reference of the next round, so the bar only ever rises.

Exit status: 0 keep, 1 reject, 3 no axis moved. It measures and never changes the repository.
See docs/FRONTIER.md for the loop around it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "server" / "fixtures"
KEEP, REJECT, NO_GAIN = 0, 1, 3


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
    moves: Dict[str, str]       # axis -> better | worse | same


Samples = Mapping[str, Sequence[float]]     # axis -> one measurement per round


def _move(before: Sequence[float], after: Sequence[float], noise: float) -> str:
    """An axis moved when the best and the median measurement both say so.

    One lucky or disturbed run shifts either of them, rarely both.
    """
    def moved(pick: Callable[[Sequence[float]], float]) -> str:
        was, now = pick(before), pick(after)
        return "better" if now < was * (1 - noise) else "worse" if now > was * (1 + noise) else "same"

    best, typical = moved(min), moved(statistics.median)
    return best if best == typical else "same"


def judge(before: Samples, after: Samples, same_output: bool = True) -> Verdict:
    """Keep a change that improves an axis, harms none and leaves the output alone."""
    moves = {name: _move(before[name], after[name], axis.noise) for name, axis in AXES.items()}
    if not same_output or "worse" in moves.values():
        return Verdict(REJECT, moves)
    return Verdict(KEEP if "better" in moves.values() else NO_GAIN, moves)


# --- probes: run with PYTHONPATH set to the tree that is measured ----------------------------

_FINISH = """
import json, sys, time, warnings
from pathlib import Path
from afd.contracts import PostOptions
from afd.post import process
warnings.simplefilter("ignore")
begin = time.perf_counter()
process(Path(sys.argv[1]), Path(sys.argv[2]), PostOptions(fold=True), {})
print(json.dumps(time.perf_counter() - begin))
"""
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

    def finish(self, master: Path) -> Tuple[float, str]:
        """Seconds, and a digest of the audio file and of what the manifest says about it."""
        output = self.work / (master.stem + ".flac")
        seconds = json.loads(self.python("-c", _FINISH, str(master), str(output)))
        manifest = Path(str(output) + ".json")
        described = json.loads(manifest.read_text(encoding="utf-8"))
        digest = hashlib.sha256(output.read_bytes())
        digest.update(json.dumps([described["trim"], described["analysis"]], sort_keys=True).encode())
        output.unlink()
        manifest.unlink()
        return seconds, digest.hexdigest()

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


def measure(revision: str, seconds: int, rounds: int) -> Tuple[Samples, Samples, bool]:
    """(reference, working tree, whether both wrote the same files)."""
    with tempfile.TemporaryDirectory(prefix="afd-frontier-") as name:
        work = Path(name)
        wide, stereo = _masters(work, seconds)
        trees = [Tree(_checkout(revision, work / "reference"), work / "before"), Tree(ROOT, work / "after")]
        samples: List[Dict[str, List[float]]] = [{axis: [] for axis in AXES} for _ in trees]
        digests: List[List[str]] = [[], []]
        for _ in range(rounds):
            # The order within a round alternates too, so a drift of the machine favours neither.
            for tree, sample, digest in zip(trees, samples, digests):
                for axis, master in (("finish_wide", wide), ("finish_stereo", stereo)):
                    taken, written = tree.finish(master)
                    sample[axis].append(taken)
                    digest.append(written)
                sample["analyze"].append(tree.analyze(stereo))
                sample["startup"].append(tree.startup())
                sample["queries"].append(tree.queries())
            for side in (trees, samples, digests):
                side.reverse()
        if rounds % 2:
            for side in (trees, samples, digests):
                side.reverse()
        return samples[0], samples[1], digests[0] == digests[1]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the working tree with a revision, axis by axis.")
    parser.add_argument("--against", default="main", metavar="REV", help="reference revision (default: main)")
    parser.add_argument("--seconds", type=int, default=60, help="length of the synthesized captures (default: 60)")
    parser.add_argument("--rounds", type=int, default=5, help="measurements per tree (default: 5)")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    if args.seconds < 1 or args.rounds < 1:
        parser.error("--seconds and --rounds must be positive")

    before, after, same_output = measure(args.against, args.seconds, args.rounds)
    verdict = judge(before, after, same_output)
    word = {KEEP: "keep", REJECT: "reject", NO_GAIN: "no gain"}[verdict.status]
    if args.json:
        document: Dict[str, Any] = {"against": args.against, "before": before, "after": after,
                                    "moves": verdict.moves, "same_output": same_output, "verdict": word}
        print(json.dumps(document, sort_keys=True))
        return verdict.status
    print("%-14s %10s %10s  %-7s %s" % ("axis", args.against[:10], "now", "", "what it is"))
    for name, axis in AXES.items():
        form = "%.3f" + axis.unit if axis.unit else "%.0f"
        print("%-14s %10s %10s  %-7s %s" % (
            name, form % min(before[name]), form % min(after[name]), verdict.moves[name], axis.meaning))
    print("output:        %s" % ("identical" if same_output else "DIFFERENT"))
    print("verdict:       %s" % word)
    return verdict.status


if __name__ == "__main__":
    raise SystemExit(main())
