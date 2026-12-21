"""The rule of tools/frontier.py: keep what improves an axis and harms none."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "afd_frontier", str(Path(__file__).resolve().parents[1] / "tools" / "frontier.py"))
frontier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(frontier)

BASE = {name: [10.0, 10.5, 11.0] for name in frontier.AXES}


class JudgeTests(unittest.TestCase):
    def status(self, same_output=True, **after):
        moved = {name: value if isinstance(value, list) else [value] * 3 for name, value in after.items()}
        return frontier.judge(BASE, dict(BASE, **moved), same_output).status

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
        self.assertEqual(self.status(finish_wide=[5.0, 10.5, 11.0]), frontier.NO_GAIN)
        self.assertEqual(self.status(finish_wide=[10.0, 14.0, 15.0]), frontier.NO_GAIN)


if __name__ == "__main__":
    unittest.main()
