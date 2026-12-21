# Improving afd, round by round

`tools/frontier.py` lets afd be improved in rounds, by a person or by an agent, without giving
back what an earlier round won. It measures the working tree against a reference revision on
every axis that matters and says whether to keep the change.

```sh
python3 tools/frontier.py --against main
```

One round:

1. Run it on an unchanged tree if you do not know the numbers. Profile the axis with the most
   left to gain.
2. Make one change.
3. Run `tests/run.sh`, and `AFD_LIVE=1 tests/run.sh` when the server or the recorder is touched.
4. Run `tools/frontier.py` against the last accepted commit.
   - **keep** (exit 0): some axis is better, none is worse, the output is identical. Commit; that
     commit is the reference of the next round.
   - **reject** (exit 1): an axis got worse or the output changed. Drop the change or fix it.
   - **no gain** (exit 3): nothing moved beyond the noise. Keep it only for another reason, such
     as simpler code or a new capability.
5. Stop after two rounds in a row without a gain.

The method improves itself the same way. When a round finds a cost that no axis shows, add an
axis for it: an entry in `AXES` and a probe that works on older revisions too. When a new
capability has a cost worth guarding, give it an axis in the same change. Axes are added, never
loosened to let a change through.

A change that is meant to alter the output (another dither, a corrected measurement) is always
rejected here: that decision needs a person and a test of its own.

The tool only measures. It does not commit, push or merge. A timing counts as moved only when
the best and the median of several alternating runs agree; on a busy machine raise `--rounds` or
`--seconds`. It needs `git` and `ffmpeg`.
