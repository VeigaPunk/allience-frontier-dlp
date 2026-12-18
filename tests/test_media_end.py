import copy
import json
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

from afd.media_end import MediaEndParser, SampleError

ROOT = Path(__file__).resolve().parents[1]


def _sample(
    obs_id,
    seq,
    *,
    surface_id="media-a",
    paused=False,
    ended=False,
    events=(),
    source="src-a",
    include_endpoint=True,
):
    sample = {
        "obs_id": obs_id,
        "seq": seq,
        "surface": {
            "id": surface_id,
            "paused": paused,
            "ended": ended,
            "events": [
                {"type": kind, "id": media_id} for kind, media_id in events
            ],
        },
    }
    if include_endpoint:
        sample["endpoint"] = {"source": source}
    return sample


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.parser = MediaEndParser(confirm_s=1.0)
        self.seq = 0

    def feed(self, now, **kwargs):
        self.seq += 1
        return self.parser.observe(
            _sample("obs-%d" % self.seq, self.seq, **kwargs), now
        )

    def test_startup_ended_is_ignored_until_target_plays(self):
        self.assertIsNone(self.feed(0.0, paused=True, ended=True))
        self.assertIsNone(self.feed(50.0, paused=True, ended=True))
        self.assertIsNone(self.feed(60.0, paused=True, ended=True))

        self.assertIsNone(self.feed(61.0))  # actively playing: arm
        self.assertIsNone(self.feed(62.0, paused=True, ended=True))
        self.assertIsNone(self.feed(62.9, paused=True, ended=True))
        decision = self.feed(63.0, paused=True, ended=True)

        self.assertEqual(decision["action"], "stop")
        self.assertEqual(decision["reason"], "program-ended")
        self.assertEqual(decision["media_id"], "media-a")
        self.assertEqual(decision["obs_id"], "obs-7")

    def test_ended_then_playing_cancels_the_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, paused=True, ended=True))
        self.assertIsNone(self.feed(1.5, paused=True, ended=True))
        # This observation would confirm the first candidate; playing cancels
        # it before the confirmation check.
        self.assertIsNone(self.feed(2.0))

        self.assertIsNone(self.feed(3.0, paused=True, ended=True))
        self.assertIsNone(self.feed(3.5, paused=True, ended=True))
        decision = self.feed(4.0, paused=True, ended=True)
        self.assertEqual(decision["reason"], "program-ended")

    def test_persistent_ended_stops_once_after_confirmation(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, paused=True, ended=True))
        self.assertIsNone(self.feed(1.9, paused=True, ended=True))
        decision = self.feed(2.0, paused=True, ended=True)

        self.assertEqual(
            decision,
            {
                "action": "stop",
                "reason": "program-ended",
                "media_id": "media-a",
                "obs_id": "obs-4",
            },
        )
        self.assertIsNone(self.feed(3.0))
        self.assertIsNone(self.feed(4.0, paused=True, ended=True))

    def test_paused_snapshot_keeps_a_pending_ended_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, paused=True, ended=True))
        self.assertIsNone(self.feed(1.5, paused=True))
        self.assertIsNone(self.feed(1.9, paused=True))
        decision = self.feed(2.0, paused=True)

        self.assertEqual(decision["reason"], "program-ended")
        self.assertEqual(decision["media_id"], "media-a")

    def test_ended_event_candidate_survives_paused_snapshots(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(
            self.feed(1.0, paused=True, events=[("ended", None)])
        )
        self.assertIsNone(self.feed(1.5, paused=True))
        decision = self.feed(2.0, paused=True)

        self.assertEqual(decision["reason"], "program-ended")
        self.assertEqual(decision["media_id"], "media-a")

    def test_pause_alone_never_starts_an_ended_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(
            self.feed(10.0, paused=True, events=[("pause", None), ("play", None)])
        )
        self.assertIsNone(self.feed(20.0, paused=True))

    def test_playing_event_cancels_a_pending_ended_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, paused=True, ended=True))
        self.assertIsNone(
            self.feed(1.5, paused=True, events=[("playing", None)])
        )
        self.assertIsNone(self.feed(2.0, paused=True))

        self.assertIsNone(self.feed(3.0, paused=True, ended=True))
        decision = self.feed(4.0, paused=True, ended=True)
        self.assertEqual(decision["reason"], "program-ended")

    def test_pause_play_and_raw_events_never_terminate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(
            self.feed(
                1.0,
                paused=True,
                events=[("pause", None), ("play", None)],
            )
        )
        self.assertIsNone(
            self.feed(
                2.0,
                paused=True,
                events=[
                    ("waiting", None),
                    ("stalled", None),
                    ("hidden", None),
                    ("raw-input", "some-id"),
                ],
            )
        )
        self.assertIsNone(self.feed(10.0, paused=True))
        self.assertIsNone(self.feed(11.0))

    def test_unknown_events_do_not_arm_the_parser(self):
        self.assertIsNone(
            self.feed(0.0, paused=True, events=[("waiting", None), ("stalled", None)])
        )
        # An ended snapshot is startup noise because nothing armed playback.
        self.assertIsNone(self.feed(100.0, paused=True, ended=True))

    def test_surface_id_change_confirms_endpoint_changed(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(0.5, surface_id="media-b", paused=True))
        self.assertIsNone(self.feed(1.4, surface_id="media-b", paused=True))
        decision = self.feed(1.5, surface_id="media-b", paused=True)

        self.assertEqual(decision["action"], "stop")
        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "surface")
        self.assertEqual(decision["baseline"], "media-a")
        self.assertEqual(decision["new"], "media-b")
        self.assertEqual(decision["obs_id"], "obs-4")

    def test_endpoint_source_change_confirms_endpoint_changed(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, source="src-b"))
        self.assertIsNone(self.feed(1.9, source="src-b"))
        decision = self.feed(2.0, source="src-b")

        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "endpoint")
        self.assertEqual(decision["baseline"], "src-a")
        self.assertEqual(decision["new"], "src-b")
        self.assertEqual(decision["obs_id"], "obs-4")

    def test_a_different_changed_identity_restarts_the_window(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, surface_id="media-b", paused=True))
        self.assertIsNone(self.feed(1.6, surface_id="media-c", paused=True))
        self.assertIsNone(self.feed(2.5, surface_id="media-c", paused=True))
        decision = self.feed(2.6, surface_id="media-c", paused=True)

        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["new"], "media-c")

    def test_surface_returning_to_baseline_cancels_the_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, surface_id="media-b", paused=True))
        self.assertIsNone(self.feed(1.5, surface_id="media-a", paused=True))
        self.assertIsNone(self.feed(5.0, surface_id="media-a", paused=True))

    def test_unknown_endpoint_cancels_only_the_network_candidate(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, surface_id="media-b", source="src-b"))
        self.assertIsNone(self.feed(1.5, surface_id="media-b", source=None))
        self.assertIsNone(self.feed(1.9, surface_id="media-b", source="src-a"))
        decision = self.feed(2.0, surface_id="media-b", source="src-a")

        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "surface")
        self.assertEqual(decision["baseline"], "media-a")
        self.assertEqual(decision["new"], "media-b")

    def test_transient_endpoint_change_and_unknown_recovery_do_not_stop(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(self.feed(1.0, source="src-b"))
        self.assertIsNone(self.feed(1.5, source="src-a"))
        self.assertIsNone(self.feed(2.5, source="src-a"))

        self.assertIsNone(self.feed(3.0, source="src-b"))
        self.assertIsNone(self.feed(3.5, source=None))
        self.assertIsNone(self.feed(4.5, source=None))

        self.assertIsNone(self.feed(5.0, source="src-b"))
        self.assertIsNone(self.feed(5.9, source="src-b"))
        decision = self.feed(6.0, source="src-b")
        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "endpoint")

    def test_no_endpoint_decision_before_arming(self):
        self.assertIsNone(
            self.feed(0.0, paused=True, surface_id="media-a", source="src-a")
        )
        self.assertIsNone(
            self.feed(0.5, paused=True, surface_id="media-b", source="src-b")
        )
        # More than confirm_s has passed, but the target never played.
        self.assertIsNone(
            self.feed(5.0, paused=True, surface_id="media-b", source="src-b")
        )

        # Arming starts the confirmation windows at this observation.
        self.assertIsNone(
            self.feed(5.1, paused=False, surface_id="media-b", source="src-b")
        )
        self.assertIsNone(
            self.feed(6.0, paused=False, surface_id="media-b", source="src-b")
        )
        decision = self.feed(6.1, paused=False, surface_id="media-b", source="src-b")

        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "surface+endpoint")
        self.assertEqual(decision["baseline"], "media-a")
        self.assertEqual(decision["new"], "media-b")
        self.assertEqual(decision["endpoint_baseline"], "src-a")
        self.assertEqual(decision["endpoint_new"], "src-b")

    def test_endpoint_changed_wins_when_both_are_ready(self):
        self.assertIsNone(self.feed(0.0))
        self.assertIsNone(
            self.feed(
                1.0,
                paused=True,
                ended=True,
                surface_id="media-b",
                source="src-b",
            )
        )
        self.assertIsNone(
            self.feed(
                1.9,
                paused=True,
                ended=True,
                surface_id="media-b",
                source="src-b",
            )
        )
        decision = self.feed(
            2.0,
            paused=True,
            ended=True,
            surface_id="media-b",
            source="src-b",
        )

        self.assertEqual(decision["reason"], "endpoint-changed")
        self.assertEqual(decision["change"], "surface+endpoint")
        self.assertEqual(decision["obs_id"], "obs-4")

    def test_replayed_obs_id_is_a_noop(self):
        self.assertIsNone(self.parser.observe(_sample("arm", 1), 0.0))
        self.assertIsNone(
            self.parser.observe(_sample("ended", 2, paused=True, ended=True), 1.0)
        )
        # Same observation id with a playing payload and a larger seq: it must
        # not cancel the ended candidate.
        self.assertIsNone(self.parser.observe(_sample("ended", 3), 1.5))
        decision = self.parser.observe(
            _sample("after", 4, paused=True, ended=True), 2.0
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision["reason"], "program-ended")

    def test_stale_seq_is_ignored(self):
        self.assertIsNone(self.parser.observe(_sample("arm", 1), 0.0))
        self.assertIsNone(
            self.parser.observe(_sample("ended", 5, paused=True, ended=True), 1.0)
        )
        # Out-of-order playing observations must not cancel the candidate.
        self.assertIsNone(
            self.parser.observe(_sample("stale", 4), 1.5)
        )
        self.assertIsNone(
            self.parser.observe(_sample("equal", 5), 1.6)
        )
        decision = self.parser.observe(
            _sample("after", 6, paused=True, ended=True), 2.0
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision["reason"], "program-ended")

    def test_late_events_cannot_undo_a_latched_decision(self):
        self.assertIsNone(self.parser.observe(_sample("arm", 1), 0.0))
        self.assertIsNone(
            self.parser.observe(_sample("ended", 2, paused=True, ended=True), 1.0)
        )
        decision = self.parser.observe(
            _sample("stop", 3, paused=True, ended=True), 2.0
        )
        self.assertEqual(decision["reason"], "program-ended")

        self.assertIsNone(self.parser.observe(_sample("late", 4), 3.0))
        self.assertIsNone(
            self.parser.observe(
                _sample("late-ended", 5, paused=True, ended=True), 4.0
            )
        )

    def test_endpoint_data_is_not_required_for_program_end(self):
        self.assertIsNone(
            self.parser.observe(_sample("arm", 1, include_endpoint=False), 0.0)
        )
        self.assertIsNone(
            self.parser.observe(
                _sample("ended", 2, paused=True, ended=True, include_endpoint=False),
                1.0,
            )
        )
        decision = self.parser.observe(
            _sample("stop", 3, paused=True, ended=True, include_endpoint=False),
            2.0,
        )
        self.assertEqual(decision["reason"], "program-ended")


class ValidationTests(unittest.TestCase):
    def test_malformed_samples_are_rejected_clearly(self):
        base = _sample("o1", 1)
        cases = []

        cases.append(("not an object", ["not", "an", "object"]))
        sample = copy.deepcopy(base)
        del sample["obs_id"]
        cases.append(("missing obs_id", sample))
        sample = copy.deepcopy(base)
        sample["obs_id"] = ""
        cases.append(("empty obs_id", sample))
        sample = copy.deepcopy(base)
        sample["seq"] = True
        cases.append(("boolean seq", sample))
        sample = copy.deepcopy(base)
        del sample["surface"]
        cases.append(("missing surface", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["id"] = 5
        cases.append(("non-string surface id", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["paused"] = "false"
        cases.append(("non-boolean paused", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["ended"] = 0
        cases.append(("non-boolean ended", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["events"] = {"type": "playing"}
        cases.append(("non-list events", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["events"] = [{"id": None}]
        cases.append(("event without type", sample))
        sample = copy.deepcopy(base)
        sample["surface"]["events"] = [{"type": "ended", "id": 7}]
        cases.append(("event with non-string id", sample))
        sample = copy.deepcopy(base)
        sample["endpoint"] = "src-a"
        cases.append(("non-object endpoint", sample))
        sample = copy.deepcopy(base)
        sample["endpoint"]["source"] = 7
        cases.append(("non-string endpoint source", sample))

        parser = MediaEndParser()
        for label, sample in cases:
            with self.subTest(label):
                with self.assertRaises(SampleError) as caught:
                    parser.observe(sample, 0.0)
                self.assertTrue(str(caught.exception))

    def test_invalid_time_and_confirmation_window_are_rejected(self):
        parser = MediaEndParser()
        for now in (float("nan"), float("inf"), True, "1"):
            with self.subTest(now=now):
                with self.assertRaises(ValueError):
                    parser.observe(_sample("o1", 1), now)
        for confirm_s in (0, -1.0, float("nan"), float("inf"), True):
            with self.subTest(confirm_s=confirm_s):
                with self.assertRaises(ValueError):
                    MediaEndParser(confirm_s)


class CliTests(unittest.TestCase):
    def _start(self, confirm_s):
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "afd.media_end",
                "--confirm-s",
                confirm_s,
            ],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _write(self, process, line):
        process.stdin.write(line + "\n")
        process.stdin.flush()

    def _read_line(self, process, timeout=5.0):
        ready, _, _ = select.select([process.stdout], [], [], timeout)
        self.assertTrue(ready, "CLI produced no output within %.1fs" % timeout)
        line = process.stdout.readline()
        self.assertTrue(line, "CLI closed stdout without a line")
        return json.loads(line)

    def _assert_silent(self, process, seconds=0.1):
        ready, _, _ = select.select([process.stdout], [], [], seconds)
        self.assertFalse(ready, "CLI emitted unexpected output")

    def _finish(self, process):
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
        try:
            process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        return process.returncode

    def _cleanup(self, process):
        if process.poll() is None:
            process.kill()
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def test_cli_is_silent_until_stop_and_flushes_the_decision(self):
        process = self._start("0.2")
        try:
            self._write(process, json.dumps(_sample("arm", 1)))
            self._write(
                process,
                json.dumps(_sample("ended", 2, paused=True, ended=True)),
            )
            # The malformed line is a handshake: reading its error proves the
            # two nonterminal samples above have already been observed.
            self._write(process, "{")
            handshake = self._read_line(process)
            self.assertEqual(handshake["action"], "error")
            self._assert_silent(process, 0.1)

            time.sleep(0.25)
            self._write(
                process,
                json.dumps(_sample("ended-again", 3, paused=True, ended=True)),
            )
            decision = self._read_line(process)
            self.assertEqual(decision["action"], "stop")
            self.assertEqual(decision["reason"], "program-ended")
            self.assertEqual(decision["media_id"], "media-a")
            self.assertEqual(decision["obs_id"], "ended-again")

            # A late ended observation must not stop a second time; the error
            # handshake again proves the sample was consumed.
            self._write(
                process,
                json.dumps(_sample("late", 4, paused=True, ended=True)),
            )
            self._write(process, "{")
            late_handshake = self._read_line(process)
            self.assertEqual(late_handshake["action"], "error")
            self._assert_silent(process, 0.1)

            self.assertEqual(self._finish(process), 0)
            self.assertEqual(process.stderr.read(), "")
        finally:
            self._cleanup(process)

    def test_cli_reports_malformed_input_and_keeps_reading(self):
        process = self._start("0.05")
        try:
            self._write(process, "not json")
            first = self._read_line(process)
            self.assertEqual(first["action"], "error")
            self.assertIn("invalid JSON", first["error"])

            self._write(
                process, json.dumps({"obs_id": "missing-surface", "seq": 2})
            )
            second = self._read_line(process)
            self.assertEqual(second["action"], "error")
            self.assertIn("surface", second["error"])

            self._write(process, json.dumps(_sample("arm", 1)))
            self._write(
                process,
                json.dumps(_sample("ended", 2, paused=True, ended=True)),
            )
            # Again a handshake proving the valid samples were consumed.
            self._write(process, "[]")
            third = self._read_line(process)
            self.assertEqual(third["action"], "error")

            time.sleep(0.1)
            self._write(
                process,
                json.dumps(_sample("ended-again", 3, paused=True, ended=True)),
            )
            decision = self._read_line(process)
            self.assertEqual(decision["action"], "stop")
            self.assertEqual(decision["reason"], "program-ended")

            self.assertEqual(self._finish(process), 0)
            self.assertEqual(process.stderr.read(), "")
        finally:
            self._cleanup(process)


if __name__ == "__main__":
    unittest.main()
