"""The rule of tools/frontier.py: keep what improves an axis and harms none."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import itertools
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.scratch import scratch_root

REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("afd_frontier", str(REPO / "tools" / "frontier.py"))
frontier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(frontier)

BASE = {name: [10.0, 10.2, 10.5, 10.8, 11.0] for name in frontier.AXES}
BASE["queries"] = [10] * 5


class JudgeTests(unittest.TestCase):
    def status(self, same_output=True, same_code=False, **after):
        moved = {name: value if isinstance(value, list) else [value] * 5 for name, value in after.items()}
        return frontier.judge(BASE, dict(BASE, **moved), same_output, same_code).status

    def test_a_gain_without_harm_is_kept(self):
        self.assertEqual(self.status(finish_wide=5.0), frontier.KEEP)
        self.assertEqual(self.status(queries=9), frontier.KEEP)

    def test_a_gain_does_not_pay_for_a_loss(self):
        self.assertEqual(self.status(finish_wide=1.0, startup=20.0), frontier.REJECT)
        self.assertEqual(self.status(finish_wide=1.0, queries=11), frontier.REJECT)

    def test_a_gain_does_not_pay_for_different_output(self):
        self.assertEqual(self.status(same_output=False, finish_wide=1.0), frontier.REJECT)

    def test_noise_is_not_a_gain(self):
        self.assertEqual(self.status(), frontier.NO_GAIN)
        self.assertEqual(self.status(finish_wide=9.5, startup=10.5), frontier.NO_GAIN)

    def test_one_odd_run_moves_nothing(self):
        self.assertEqual(self.status(finish_wide=[5.0, 10.2, 10.5, 10.8, 11.0]), frontier.NO_GAIN)
        self.assertEqual(self.status(finish_wide=[10.0, 10.2, 14.0, 14.5, 15.0]), frontier.NO_GAIN)

    def test_a_move_that_may_be_chance_is_neither_a_loss_nor_a_gain(self):
        # Best and median are 20 % up, but the two sets of measurements overlap.
        mixed = [12.0, 12.2, 12.6, 13.0, 14.0]
        before = dict(BASE, finish_wide=[10.0, 10.2, 10.5, 12.5, 13.5])
        verdict = frontier.judge(before, dict(BASE, finish_wide=mixed))
        self.assertEqual((verdict.status, verdict.moves["finish_wide"]), (frontier.NO_GAIN, "worse?"))
        # A possible loss is not ignored either: it keeps a gain elsewhere from being accepted.
        verdict = frontier.judge(before, dict(BASE, finish_wide=mixed, analyze=[1.0] * 5))
        self.assertEqual((verdict.status, verdict.moves["analyze"]), (frontier.NO_GAIN, "better"))
        self.assertEqual(frontier.judge(dict(BASE, finish_wide=mixed), before).moves["finish_wide"], "better?")

    def test_the_same_code_never_moves(self):
        self.assertEqual(self.status(same_code=True, finish_wide=100.0, startup=1.0), frontier.NO_GAIN)

    def test_wide_noise_alone_is_hardly_ever_a_verdict(self):
        # Both sides from one lopsided distribution that spreads threefold, as on a busy machine.
        draw = random.Random(20261221)
        decided = 0
        for _ in range(500):
            before, after = ({name: [1.0 + 2.2 * draw.random() ** 2 for _ in range(5)] for name in BASE}
                             for _ in range(2))
            before["queries"] = after["queries"] = [3] * 5
            decided += frontier.judge(before, after).status != frontier.NO_GAIN
        self.assertLess(decided / 500, 2 * 4 * frontier.CHANCE)     # both directions of four timings

    def test_chance_counts_the_orders_at_least_as_extreme(self):
        for low, high in (([1, 2, 3, 4, 5], [6, 7, 8, 9, 10]), ([1, 3, 6], [2, 4, 5, 7]), ([5, 6], [1, 2, 3])):
            def inversions(values):
                return sum(x > y for x in values for y in low + high if y not in values)
            orders = [inversions(chosen) for chosen in itertools.combinations(low + high, len(low))]
            expected = sum(order <= inversions(low) for order in orders) / len(orders)
            self.assertAlmostEqual(frontier._chance(low, high), expected)


class MeasureTests(unittest.TestCase):
    """The whole tool on a repository of its own that holds a copy of afd."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="frontier-", dir=str(scratch_root("frontier"))))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        shutil.copytree(str(REPO / "afd"), str(self.root / "afd"), ignore=shutil.ignore_patterns("__pycache__"))
        for command in (("init", "-q"), ("add", "afd"),
                        ("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "base")):
            subprocess.run(["git", "-C", str(self.root), *command], check=True)
        patcher = mock.patch.object(frontier, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_tool(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                status = frontier.main(["--json", "--seconds", "1", *arguments])
            except SystemExit as exc:
                status = exc.code
        return status, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_an_unchanged_tree_is_no_gain(self):
        status, document, _ = self.run_tool("--against", "HEAD")
        self.assertEqual(status, frontier.NO_GAIN)
        self.assertEqual((document["verdict"], document["same_code"], document["changed"]), ("no gain", True, []))
        self.assertEqual({len(taken) for taken in document["after"].values()}, {5})

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
    def test_a_change_in_any_part_of_the_manifest_is_different_output(self):
        core = self.root / "afd" / "post" / "core.py"
        code = core.read_text(encoding="utf-8")
        changes = {
            "schema": ('"schema": contracts.MANIFEST_SCHEMA', '"schema": "other"'),
            "tool": ('"name": "afd.post"', '"name": "other"'),
            "source": ('context.get("source", {})', '{}'),
            "capture": ('context.get("capture", {})', '{}'),
            "trim": ('"enabled": options.trim', '"enabled": None'),
            "analysis": ('"rate": value.rate', '"rate": 1'),
            "output": ('"notes": list(result.notes)', '"notes": []'),
        }
        for old, new in changes.values():
            self.assertEqual(code.count(old), 1, old)
            code = code.replace(old, new)
        core.write_text(code, encoding="utf-8")
        measured = frontier.measure("HEAD", 1, 1)
        self.assertEqual(measured.changed, sorted(changes))
        self.assertFalse(measured.same_code)

    def test_what_cannot_be_measured_is_not_a_rejection(self):
        status, document, error = self.run_tool("--against", "no-such-revision")
        self.assertEqual((status, document), (frontier.FAILED, None))
        self.assertIn("not measured", error)

    def test_usage_errors(self):
        for arguments in (("--rounds", "4"), ("--seconds", "0"), ("--agains", "HEAD"), ("extra",)):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_tool(*arguments)[0], 2)


if __name__ == "__main__":
    unittest.main()
