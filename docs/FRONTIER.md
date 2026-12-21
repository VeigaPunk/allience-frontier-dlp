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
   - **no gain** (exit 3): nothing moved beyond the noise, or an axis shows `worse?`. Keep it
     only for another reason, such as simpler code or a new capability.
   - exit 2: nothing was measured, because of a usage error, an unknown revision or code that
     does not run.
5. Stop after two rounds in a row without a gain.

The method improves itself the same way. When a round finds a cost that no axis shows, add an
axis for it: an entry in `AXES` and a probe that works on older revisions too. When a new
capability has a cost worth guarding, give it an axis in the same change. Axes are added, never
loosened to let a change through.

The output is the audio file and every section of its manifest, except for the directory it was
written to. A change that is meant to alter any of it (another dither, a corrected measurement,
a new manifest key) is always rejected here: that decision needs a person and a test of its own.

The tool only measures. It does not commit, push or merge. A timing counts as moved only when
the best and the median of several alternating runs agree on more than the tolerance of the axis,
and when two equal trees would order their measurements that clearly in at most 1 of 200 cases
(an exact rank-sum test, which holds however busy the machine is). A move that fails only the
last condition is shown as `better?` or `worse?` and is neither a gain nor a loss, but a `worse?`
keeps the change from being accepted: raise `--rounds` or `--seconds` to settle it. A tree whose
`afd/` equals the reference is always *no gain*. It needs `git` and `ffmpeg`.
