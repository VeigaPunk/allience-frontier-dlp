"""Hermetic tests for afd.session: lock, identity, transitions, stop and the worker."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

from afd import contracts, runner, session

from ..scratch import scratch_root


SCRATCH = scratch_root("session-tests")


class FakeServer:
    def __init__(self, state_name: str = "inactive") -> None:
        self.state_name = state_name
        self.calls = []
        self.repairs = 0
        self.repair_warnings = []

    def state(self) -> str:
        self.calls.append("state")
        return self.state_name

    def repair(self) -> contracts.RestoreReport:
        self.calls.append("repair")
        self.repairs += 1
        return contracts.RestoreReport(warnings=tuple(self.repair_warnings))


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime = Path(tempfile.mkdtemp(prefix="rt-", dir=str(SCRATCH)))
        self.environment = {
            key: os.environ.get(key)
            for key in ("AFD_RUNTIME_DIR", "AFD_NOTIFY", "AFD_CONFIG")
        }
        os.environ["AFD_RUNTIME_DIR"] = str(self.runtime)
        os.environ["AFD_NOTIFY"] = "false"
        os.environ["AFD_CONFIG"] = str(self.runtime / "missing-config")
        self.addCleanup(self._restore_environment)
        # The fake workers of these tests never open a tap; do not wait for them to.
        grace = mock.patch.object(session, "_START_GRACE_S", 0.0)
        grace.start()
        self.addCleanup(grace.stop)
        self.addCleanup(shutil.rmtree, str(self.runtime), True)

    def _restore_environment(self) -> None:
        for key, value in self.environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # --- helpers -------------------------------------------------------------------------

    def _server_patch(self, fake: FakeServer):
        module = types.ModuleType("afd.server")
        module.state = fake.state
        module.repair = fake.repair
        return mock.patch.dict(sys.modules, {"afd.server": module})

    def _write_state(
        self,
        session_id: str = "session-1",
        pid: Optional[int] = None,
        start: Optional[str] = None,
        result_path: Optional[Path] = None,
        arguments=("--sink", "speakers"),
    ) -> dict:
        if pid is None:
            pid = os.getpid()
        if start is None:
            start = session._process_start_time(pid) or "0"
        if result_path is None:
            result_path = session._result_path(session_id)
        state = {
            "schema": 1,
            "session_id": session_id,
            "pid": pid,
            "start": start,
            "started_at": 1700000000.0,
            "arguments": list(arguments),
            "result": str(result_path),
            "log": str(session._log_path(session_id)),
        }
        session._write_json(session._state_path(), state)
        return state

    def _result(
        self,
        state: dict,
        outputs=(),
        status: str = "ok",
        exit_code: int = 0,
        message: str = "",
    ) -> dict:
        master = self.runtime / "master.flac"
        return {
            "schema": 1,
            "session_id": state["session_id"],
            "status": status,
            "exit_code": exit_code,
            "message": message,
            "outputs": [{"path": str(Path(path))} for path in outputs],
            "capture": {
                "master_path": str(master),
                "duration_s": 1.25,
                "layout": "stereo",
                "channels": ["front-left", "front-right"],
            },
            "source": {"mode": "monitor", "streams": []},
            "master_path": str(master),
            "master_kept": False,
            "command_exit_status": None,
        }

    def _impossible_identity(self) -> tuple:
        return 999999, "1"

    def _run_text(self, function, *args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = function(*args)
        return int(code), out.getvalue(), err.getvalue()

    def _run_json(self, function, *args):
        code, text, err = self._run_text(function, *args)
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 1, "JSON output must be one line, got %r" % text)
        self.assertTrue(text.endswith("\n"))
        return code, json.loads(lines[0]), err

    def _write_stat(self, proc_root: Path, pid: int, state: str, start: str, comm: str = "python") -> None:
        directory = proc_root / str(pid)
        directory.mkdir(parents=True, exist_ok=True)
        # After the command name: state, fields 4..21, then the start time (field 22).
        tail = [state] + ["0"] * 18 + [str(start)]
        (directory / "stat").write_text(
            "%d (%s) %s\n" % (pid, comm, " ".join(tail)),
            encoding="utf-8",
        )

    # --- status --------------------------------------------------------------------------

    def test_status_inactive_human_and_json(self) -> None:
        fake = FakeServer("inactive")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.status)
            self.assertEqual(code, int(contracts.Exit.NOT_ACTIVE))
            self.assertEqual(text, "inactive\n")
            self.assertEqual(err, "")

            code, payload, err = self._run_json(session.status, True)
            self.assertEqual(code, int(contracts.Exit.NOT_ACTIVE))
            self.assertEqual(payload, {"state": "inactive", "pid": None})
            self.assertEqual(err, "")
        self.assertEqual(fake.repairs, 0)

    def test_status_active_and_pid_reuse_stale(self) -> None:
        fake = FakeServer("inactive")
        state = self._write_state("active-1")
        pid = state["pid"]
        with self._server_patch(fake):
            code, text, err = self._run_text(session.status)
            self.assertEqual((code, text, err), (int(contracts.Exit.OK), "active\n", ""))
            code, payload, err = self._run_json(session.status, True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(payload["state"], "active")
            self.assertEqual(payload["pid"], pid)
            self.assertEqual(payload["session_id"], "active-1")
            self.assertEqual(err, "")

            # Same pid, different start time: the pid was reused, the worker is gone.
            self._write_state("active-1", pid=pid, start="not-the-same-start")
            code, text, err = self._run_text(session.status)
            self.assertEqual((code, text, err), (int(contracts.Exit.NOT_ACTIVE), "stale\n", ""))
            code, payload, err = self._run_json(session.status, True)
            self.assertEqual(code, int(contracts.Exit.NOT_ACTIVE))
            self.assertEqual(payload["state"], "stale")
            self.assertEqual(payload["pid"], pid)
        self.assertEqual(fake.calls, [])

    def test_status_uses_server_state_without_session_file(self) -> None:
        stale = FakeServer("stale")
        with self._server_patch(stale):
            code, text, err = self._run_text(session.status)
            self.assertEqual((code, text, err), (int(contracts.Exit.NOT_ACTIVE), "stale\n", ""))
        self.assertEqual(stale.repairs, 0)
        self.assertEqual(stale.calls, ["state"])

        active = FakeServer("active")
        with self._server_patch(active):
            code, payload, err = self._run_json(session.status, True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(payload, {"state": "active", "pid": None})
            self.assertEqual(err, "")

    # --- lock and busy -------------------------------------------------------------------

    def test_transitions_report_busy_while_the_lock_is_held(self) -> None:
        with session._transition_lock():
            for call in (lambda: session.start([]), session.stop, lambda: session.toggle([])):
                with self.assertRaises(contracts.Busy) as caught:
                    call()
                self.assertEqual(caught.exception.exit_code, contracts.Exit.BUSY)
        self.assertFalse(session._state_path().exists())

    def test_cli_maps_busy_to_exit_75(self) -> None:
        from afd import cli

        err = io.StringIO()
        with session._transition_lock():
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = cli.main(["start"])
        self.assertEqual(code, int(contracts.Exit.BUSY))
        self.assertIn("another afd session command is running", err.getvalue())

    # --- start ---------------------------------------------------------------------------

    def test_start_spawns_detached_worker_with_original_arguments(self) -> None:
        instances = []

        class Recorder:
            def __init__(self, argv, **kwargs):
                self.argv = list(argv)
                self.kwargs = kwargs
                self.pid = os.getpid()
                instances.append(self)

        arguments = ["--sink", "speakers", "-o", str(self.runtime / "out.flac")]
        fake = FakeServer("inactive")
        with mock.patch.object(session.subprocess, "Popen", Recorder), self._server_patch(fake):
            code, payload, err = self._run_json(session.start, arguments, True)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertEqual(len(instances), 1)
        spawned = instances[0]
        self.assertEqual(spawned.argv[:4], [sys.executable, "-m", "afd", "_worker"])
        session_id = spawned.argv[4]
        self.assertRegex(session_id, r"^[0-9a-f]{32}$")
        self.assertEqual(spawned.argv[5], "--")
        self.assertEqual(spawned.argv[6:], arguments)
        self.assertTrue(spawned.kwargs["start_new_session"])
        self.assertIs(spawned.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(spawned.kwargs["stderr"], subprocess.STDOUT)
        self.assertIsNotNone(spawned.kwargs["stdout"])
        root = str(Path(session.__file__).resolve().parent.parent)
        self.assertEqual(spawned.kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0], root)

        state = session._load_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["session_id"], session_id)
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(state["start"], session._process_start_time(os.getpid()))
        self.assertEqual(state["arguments"], arguments)
        self.assertEqual(payload["state"], "active")
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["session_id"], session_id)
        self.assertEqual(payload["result_path"], state["result"])
        self.assertFalse(Path(state["result"]).exists())
        self.assertTrue(Path(state["log"]).exists())

    def test_start_refuses_active_session(self) -> None:
        spawned = []

        def spawn(session_id, arguments):
            spawned.append((session_id, list(arguments)))
            return os.getpid(), session._process_start_time(os.getpid())

        fake = FakeServer("inactive")
        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(fake):
            code, payload, err = self._run_json(session.start, ["--sink", "one"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(err, "")
            first = payload["session_id"]
            with self.assertRaises(contracts.Busy):
                session.start(["--sink", "two"], True)

        self.assertEqual(len(spawned), 1)
        state = session._load_state()
        self.assertEqual(state["session_id"], first)
        self.assertEqual(state["arguments"], ["--sink", "one"])

    def test_notifications_follow_config_file_and_environment_override(self) -> None:
        config_path = self.runtime / "config"
        # The unknown key would warn through the CLI's loader; session must load quietly.
        config_path.write_text("AFD_NOTIFY=0\nUNKNOWN_NOTIFY_SETTING=1\n", encoding="utf-8")
        os.environ["AFD_CONFIG"] = str(config_path)
        os.environ.pop("AFD_NOTIFY", None)
        notifications = []

        def run(argv, **kwargs):
            notifications.append(list(argv))
            return types.SimpleNamespace(returncode=0)

        def spawn(session_id, arguments):
            return os.getpid(), session._process_start_time(os.getpid())

        fake = FakeServer("inactive")
        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(
            fake
        ), mock.patch.object(
            session.shutil, "which", return_value="/fake/notify-send"
        ), mock.patch.object(
            session.subprocess, "run", side_effect=run
        ):
            code, payload, err = self._run_json(session.start, ["--sink", "x"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(err, "")
            self.assertEqual(payload["state"], "active")
            self.assertEqual(notifications, [], "config AFD_NOTIFY=0 must disable notifications")

            session._remove(session._state_path())
            os.environ["AFD_NOTIFY"] = "true"
            code, payload, err = self._run_json(session.start, ["--sink", "x"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(err, "")

        self.assertEqual(
            notifications,
            [["/fake/notify-send", "afd", "recording in the background"]],
            "the environment variable must override the config file",
        )

    def test_start_and_toggle_refuse_a_live_foreign_capture(self) -> None:
        fake = FakeServer("active")

        def spawn(session_id, arguments):
            self.fail("a live server capture must not be replaced")

        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(fake):
            with self.assertRaises(contracts.Busy):
                session.start(["--sink", "x"])
            with self.assertRaises(contracts.Busy):
                session.toggle(["--sink", "x"])
        self.assertEqual(fake.repairs, 0)

    def test_start_repairs_stale_session_then_starts(self) -> None:
        self._write_state("stale-start", pid=999999, start="1")
        fake = FakeServer("stale")
        spawned = []

        def spawn(session_id, arguments):
            spawned.append(session_id)
            return os.getpid(), session._process_start_time(os.getpid())

        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(fake):
            code, payload, err = self._run_json(session.start, ["--sink", "fresh"], True)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertTrue(payload["repaired"])
        self.assertEqual(fake.repairs, 1)
        state = session._load_state()
        self.assertIsNotNone(state)
        self.assertNotEqual(state["session_id"], "stale-start")
        self.assertEqual(state["arguments"], ["--sink", "fresh"])
        self.assertEqual(len(spawned), 1)

    # --- toggle --------------------------------------------------------------------------

    def test_toggle_stops_active_then_starts_again(self) -> None:
        spawned = []
        signals = []

        def spawn(session_id, arguments):
            spawned.append(session_id)
            return os.getpid(), session._process_start_time(os.getpid())

        fake = FakeServer("inactive")
        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(fake):
            code, first_start, err = self._run_json(session.start, ["--sink", "x"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            old_id = first_start["session_id"]
            old_state = session._load_state()
            outputs = [self.runtime / "one.flac", self.runtime / "two.flac"]

            def signal(pid, start):
                signals.append((pid, start))
                state = session._load_state()
                session._write_json(Path(state["result"]), self._result(state, outputs))
                return True

            with mock.patch.object(session, "_signal_worker", side_effect=signal):
                code, stopped, err = self._run_json(session.toggle, ["--sink", "y"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(err, "")
            self.assertEqual(stopped["state"], "inactive")
            self.assertFalse(stopped["repaired"])
            self.assertEqual(stopped["session_id"], old_id)
            self.assertEqual([item["path"] for item in stopped["outputs"]], [str(item) for item in outputs])
            self.assertIsNone(session._load_state())
            self.assertEqual(signals, [(old_state["pid"], old_state["start"])])

            code, second_start, err = self._run_json(session.toggle, ["--sink", "y"], True)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(err, "")
            self.assertEqual(second_start["state"], "active")
            self.assertNotEqual(second_start["session_id"], old_id)
            self.assertIsNotNone(session._load_state())
        self.assertEqual(len(spawned), 2)

    def test_toggle_repairs_stale_session_then_starts(self) -> None:
        self._write_state("stale-toggle", pid=999999, start="1")
        fake = FakeServer("stale")
        spawned = []

        def spawn(session_id, arguments):
            spawned.append(session_id)
            return os.getpid(), session._process_start_time(os.getpid())

        with mock.patch.object(session, "_spawn_worker", side_effect=spawn), self._server_patch(fake):
            code, payload, err = self._run_json(session.toggle, ["--sink", "fresh"], True)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertTrue(payload["repaired"])
        self.assertEqual(payload["state"], "active")
        self.assertEqual(fake.repairs, 1)
        state = session._load_state()
        self.assertIsNotNone(state)
        self.assertNotEqual(state["session_id"], "stale-toggle")
        self.assertEqual(len(spawned), 1)

    def _spawn_alive(self, on_spawn=None):
        """A `_spawn_worker` stand-in whose worker is this (live) test process."""
        def spawn(session_id, arguments):
            if on_spawn is not None:
                on_spawn(session_id)
            return os.getpid(), session._process_start_time(os.getpid())

        return mock.patch.object(session, "_spawn_worker", side_effect=spawn)

    def test_start_reports_recording_once_the_tap_is_open(self) -> None:
        def open_tap(session_id):
            session._ready_path(session_id).write_bytes(b"")

        with self._spawn_alive(open_tap), self._server_patch(FakeServer()), mock.patch.object(
            session, "_START_GRACE_S", 5.0
        ):
            code, text, err = self._run_text(session.start, [])
            self.assertEqual((code, text, err), (0, "recording (pid %d)\n" % os.getpid(), ""))
            session._remove(session._state_path())
            code, payload, err = self._run_json(session.start, [], True)
        self.assertEqual(code, 0)
        self.assertTrue(payload["ready"])
        self.assertEqual(payload["state"], "active")

    def test_start_says_starting_while_the_worker_still_waits_for_its_target(self) -> None:
        with self._spawn_alive(), self._server_patch(FakeServer()):
            code, text, err = self._run_text(session.start, ["--app", "player", "--wait", "30"])
            self.assertEqual((code, text, err), (0, "starting (pid %d)\n" % os.getpid(), ""))
            session._remove(session._state_path())
            code, payload, err = self._run_json(session.start, [], True)
        self.assertFalse(payload["ready"])
        self.assertEqual(payload["state"], "active")

    def test_start_reports_an_immediate_worker_failure_with_its_exit_code(self) -> None:
        notifications = []

        def fail(session_id):
            session._write_json(session._result_path(session_id), {
                "schema": 1, "session_id": session_id, "status": "error",
                "exit_code": int(contracts.Exit.NOT_FOUND),
                "message": "no playback stream matches 'plaeyr'", "outputs": [],
            })

        with self._spawn_alive(fail), self._server_patch(FakeServer()), mock.patch.object(
            session, "_START_GRACE_S", 5.0
        ), mock.patch.object(session, "_notify", side_effect=lambda *a: notifications.append(a)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(contracts.AfdError) as caught:
                session.start(["--app", "plaeyr"])

        self.assertEqual(int(caught.exception.exit_code), int(contracts.Exit.NOT_FOUND))
        self.assertEqual(str(caught.exception), "no playback stream matches 'plaeyr'")
        self.assertEqual(out.getvalue(), "", "a failed start must not claim to be recording")
        self.assertEqual(notifications, [], "the worker announces its own failure")
        self.assertIsNone(session._load_state())

    def test_start_repairs_after_a_worker_that_died_without_a_result(self) -> None:
        fake = FakeServer("inactive")
        with mock.patch.object(
            session, "_spawn_worker", return_value=self._impossible_identity()
        ), self._server_patch(fake):
            with self.assertRaises(contracts.CaptureFailed) as caught:
                session.start(["--sink", "speakers"])

        self.assertEqual(fake.repairs, 1)
        self.assertIsNone(session._load_state())
        self.assertRegex(str(caught.exception), r"worker-[0-9a-f]{32}\.log")

    def test_start_forgets_earlier_sessions_but_never_a_master(self) -> None:
        old_result = session._result_path("old")
        old_log = session._log_path("old")
        master = self.runtime / "master-0123.flac"
        for path in (old_result, old_log, session._ready_path("old"), master):
            path.write_bytes(b"{}")

        with self._spawn_alive(), self._server_patch(FakeServer()):
            self._run_text(session.start, [])

        self.assertFalse(old_result.exists())
        self.assertFalse(old_log.exists())
        self.assertFalse(session._ready_path("old").exists())
        self.assertTrue(master.exists(), "a kept master is the user's recording")

    # --- a capture another afd process is running ----------------------------------------

    def test_foreground_capture_is_active_and_blocks_every_transition(self) -> None:
        # The server calls its state stale here: the worst case, where a repair would follow.
        fake = FakeServer("stale")
        with runner.capture_lock(), self._server_patch(fake), mock.patch.object(
            session, "_spawn_worker"
        ) as spawn:
            code, text, err = self._run_text(session.status)
            self.assertEqual((code, text, err), (int(contracts.Exit.OK), "active\n", ""))
            for call in (lambda: session.start([]), session.stop, lambda: session.toggle([])):
                with self.assertRaises(contracts.Busy):
                    call()
            spawn.assert_not_called()
        self.assertEqual(fake.repairs, 0, "routing of a running capture was torn down")

        with self._server_patch(fake):
            code, text, _ = self._run_text(session.status)
        self.assertEqual(text, "stale\n", "the lock must not outlive the capture")

    def test_stale_session_is_not_repaired_under_a_running_capture(self) -> None:
        self._write_state("dead", pid=999999, start="1")
        fake = FakeServer("active")
        with runner.capture_lock(), self._server_patch(fake):
            for call in (session.stop, lambda: session.start([]), lambda: session.toggle([])):
                with self.assertRaises(contracts.Busy):
                    call()
        self.assertEqual(fake.repairs, 0)
        self.assertIsNotNone(session._load_state(), "the stale session must stay repairable")

    # --- stop ----------------------------------------------------------------------------

    def test_stop_shows_the_capture_warnings_and_leaves_announcing_to_the_worker(self) -> None:
        state = self._write_state("dead-with-warnings", pid=999999, start="1")
        output = self.runtime / "finished.flac"
        result = self._result(state, [output])
        result["warnings"] = ["2 overruns while recording"]
        session._write_json(Path(state["result"]), result)
        notifications = []

        with self._server_patch(FakeServer()), mock.patch.object(
            session, "_notify", side_effect=lambda *a: notifications.append(a)
        ):
            code, text, err = self._run_text(session.stop)
            self.assertEqual(code, int(contracts.Exit.OK))
            self.assertEqual(text, "%s\n" % output)
            self.assertEqual(err, "afd: warning: 2 overruns while recording\n")

            self._write_state("dead-with-warnings", pid=999999, start="1")
            code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(err, "")
        self.assertEqual(payload["warnings"], ["2 overruns while recording"])
        self.assertEqual(notifications, [])

    def test_stop_waits_for_result_and_prints_each_output_path(self) -> None:
        state = self._write_state("waiting")
        result_path = Path(state["result"])
        outputs = [self.runtime / "first.flac", self.runtime / "second.flac"]
        result = self._result(state, outputs)
        signals = []

        def write_later():
            session._write_json(result_path, result)

        timer = threading.Timer(0.05, write_later)
        timer.daemon = True

        def signal(pid, start):
            signals.append((pid, start))
            timer.start()
            return True

        with mock.patch.object(session, "_STOP_TIMEOUT_S", 2.0), mock.patch.object(
            session, "_signal_worker", side_effect=signal
        ):
            code, text, err = self._run_text(session.stop)
        timer.join(2.0)

        self.assertFalse(timer.is_alive())
        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(text, "".join(str(path) + "\n" for path in outputs))
        self.assertEqual(err, "")
        self.assertEqual(signals, [(state["pid"], state["start"])])
        self.assertIsNone(session._load_state())
        self.assertTrue(result_path.exists())
        self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["session_id"], "waiting")

    def test_stop_json_reports_summary_and_result_path(self) -> None:
        state = self._write_state("json-stop")
        result_path = Path(state["result"])
        output = self.runtime / "track.flac"
        session._write_json(result_path, self._result(state, [output]))

        code, payload, err = self._run_json(session.stop, True)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertEqual(payload["state"], "inactive")
        self.assertFalse(payload["repaired"])
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["session_id"], "json-stop")
        self.assertEqual(payload["result_path"], str(result_path))
        self.assertEqual(payload["outputs"], [{"path": str(output)}])
        self.assertEqual(payload["capture"]["duration_s"], 1.25)
        self.assertEqual(payload["source"]["mode"], "monitor")
        self.assertEqual(payload["master_path"], str(self.runtime / "master.flac"))
        self.assertIsNone(session._load_state())

    def test_stop_reports_clean_worker_failure(self) -> None:
        state = self._write_state("failed-human")
        result_path = Path(state["result"])
        session._write_json(
            result_path,
            self._result(
                state,
                status="error",
                exit_code=int(contracts.Exit.CAPTURE_FAILED),
                message="recorder exited",
            ),
        )
        code, text, err = self._run_text(session.stop)
        self.assertEqual(code, int(contracts.Exit.CAPTURE_FAILED))
        self.assertEqual(text, "")
        self.assertEqual(err, "afd: recorder exited\n")
        self.assertIsNone(session._load_state())

        state = self._write_state("failed-json")
        result_path = Path(state["result"])
        session._write_json(
            result_path,
            self._result(
                state,
                status="error",
                exit_code=int(contracts.Exit.CAPTURE_FAILED),
                message="recorder exited",
            ),
        )
        code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(code, int(contracts.Exit.CAPTURE_FAILED))
        self.assertEqual(err, "")
        self.assertEqual(payload["state"], "inactive")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["exit_code"], int(contracts.Exit.CAPTURE_FAILED))
        self.assertEqual(payload["message"], "recorder exited")
        self.assertEqual(payload["outputs"], [])
        self.assertIsNone(session._load_state())

    def test_stop_prefers_a_finished_result_over_repair(self) -> None:
        state = self._write_state("dead-with-result", pid=999999, start="1")
        output = self.runtime / "finished.flac"
        session._write_json(Path(state["result"]), self._result(state, [output]))
        fake = FakeServer("stale")

        with self._server_patch(fake):
            code, payload, err = self._run_json(session.stop, True)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertEqual(payload["outputs"], [{"path": str(output)}])
        self.assertEqual(fake.repairs, 0)
        self.assertIsNone(session._load_state())

    def test_stop_repairs_a_dead_worker_and_reports_repaired(self) -> None:
        state = self._write_state("dead", pid=999999, start="1")
        fake = FakeServer("stale")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.stop)
        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(text, "repaired\n")
        self.assertEqual(err, "")
        self.assertEqual(fake.repairs, 1)
        self.assertIsNone(session._load_state())
        self.assertEqual(state["session_id"], "dead")

        # The dead worker had opened its tap and recorded: stop says where that capture is.
        state = self._write_state("dead-recording", pid=999999, start="1")
        master = self.runtime / "afd-master-test.caf"
        master.write_bytes(b"caff")
        session._ready_path("dead-recording").write_text(str(master), encoding="utf-8")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.stop)
            self.assertEqual((code, text), (int(contracts.Exit.OK), "repaired\n"))
            self.assertIn("afd trim %s" % master, err)
            self._write_state("dead-recording", pid=999999, start="1")
            code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(payload["master_path"], str(master))
        self.assertEqual(err, "")
        master.write_bytes(b"")
        self._write_state("dead-recording", pid=999999, start="1")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.stop)
        self.assertEqual((text, err), ("repaired\n", ""), "an empty master is nothing to recover")
        fake.repairs = 1

        state = self._write_state("dead-json", pid=999999, start="1")
        with self._server_patch(fake):
            code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertEqual(payload["state"], "inactive")
        self.assertTrue(payload["repaired"])
        self.assertEqual(payload["message"], "repaired")
        self.assertEqual(payload["session_id"], state["session_id"])
        self.assertEqual(fake.repairs, 2)
        self.assertIsNone(session._load_state())

    def test_stop_says_what_the_repair_could_not_put_right(self) -> None:
        warning = "stream 7 is on speakers instead of restored sink headphones"
        fake = FakeServer("stale")
        fake.repair_warnings = [warning]
        self._write_state("dead", pid=999999, start="1")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.stop)
            self.assertEqual((code, text), (int(contracts.Exit.OK), "repaired\n"))
            self.assertEqual(err, "afd: warning: %s\n" % warning)

            self._write_state("dead", pid=999999, start="1")
            code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(payload["warnings"], [warning])
        self.assertEqual(err, "")

    def test_stop_without_state_and_inactive_server_raises_not_active(self) -> None:
        fake = FakeServer("inactive")
        with self._server_patch(fake):
            with self.assertRaises(contracts.NotActive) as caught:
                session.stop()
        self.assertEqual(caught.exception.exit_code, contracts.Exit.NOT_ACTIVE)
        self.assertEqual(fake.repairs, 0)
        self.assertFalse(session._state_path().exists())

    def test_stop_without_state_and_active_server_raises_busy(self) -> None:
        fake = FakeServer("active")
        with self._server_patch(fake):
            with self.assertRaises(contracts.Busy) as caught:
                session.stop()
        self.assertEqual(caught.exception.exit_code, contracts.Exit.BUSY)
        self.assertEqual(fake.repairs, 0)

    def test_stop_without_state_repairs_stale_server(self) -> None:
        fake = FakeServer("stale")
        with self._server_patch(fake):
            code, payload, err = self._run_json(session.stop, True)
        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(err, "")
        self.assertTrue(payload["repaired"])
        self.assertEqual(payload["state"], "inactive")
        self.assertEqual(fake.repairs, 1)

    def test_stop_repairs_an_unreadable_state_file(self) -> None:
        session._state_path().write_text("{not json", encoding="utf-8")
        fake = FakeServer("inactive")
        with self._server_patch(fake):
            code, text, err = self._run_text(session.stop)
        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual((text, err), ("repaired\n", ""))
        self.assertEqual(fake.repairs, 1)
        self.assertIsNone(session._load_state())

    # --- worker --------------------------------------------------------------------------

    def test_worker_never_captures_without_a_registered_session(self) -> None:
        execute = mock.Mock(return_value={"outputs": []})
        with mock.patch.object(session, "_WORKER_START_TIMEOUT_S", 0.0):
            with contextlib.redirect_stderr(io.StringIO()):
                code = session.worker("unregistered", [], execute)
        self.assertEqual(code, int(contracts.Exit.FAILURE))
        execute.assert_not_called()

    def test_worker_writes_summary_before_clearing_state_without_the_lock(self) -> None:
        state = self._write_state("worker-ok")
        result_path = Path(state["result"])
        outputs = [self.runtime / "worker-out.flac"]
        summary = {
            "outputs": [{"path": str(outputs[0]), "manifest_path": None}],
            "capture": {"master_path": str(self.runtime / "worker-master.flac"), "duration_s": 2.5},
            "source": {"mode": "monitor", "streams": []},
            "master_path": str(self.runtime / "worker-master.flac"),
            "master_kept": False,
            "command_exit_status": None,
        }
        seen = []
        ordering = []
        original_clear = session._clear_state_for

        def execute(arguments, on_open):
            seen.append(list(arguments))
            return summary

        def clear(session_id):
            ordering.append(result_path.exists())
            original_clear(session_id)

        out = io.StringIO()
        with mock.patch.object(session, "_clear_state_for", side_effect=clear):
            with session._transition_lock():
                with contextlib.redirect_stdout(out):
                    code = session.worker("worker-ok", ["--sink", "x"], execute)

        self.assertEqual(code, int(contracts.Exit.OK))
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(seen, [["--sink", "x"]])
        self.assertEqual(ordering, [True])
        self.assertIsNone(session._load_state())
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["session_id"], "worker-ok")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["message"], "")
        self.assertEqual(result["outputs"], summary["outputs"])
        self.assertEqual(result["capture"], summary["capture"])
        self.assertEqual(result["source"], summary["source"])
        self.assertEqual(result["master_path"], summary["master_path"])
        self.assertFalse(result["master_kept"])
        self.assertIsNone(result["command_exit_status"])

    def test_worker_marks_the_open_tap_and_announces_how_the_capture_ended(self) -> None:
        notifications = []
        marker = session._ready_path("announce")
        seen = []

        def capture(arguments, on_open):
            seen.append(marker.exists())
            on_open(Path("/music/afd-master-test.caf"))
            seen.append(marker.read_text(encoding="utf-8"))
            return {"outputs": [{"path": "/music/take.flac"}]}

        def fail(arguments, on_open):
            on_open(Path("/music/afd-master-test.caf"))
            raise contracts.CaptureFailed("the recorder died")

        with mock.patch.object(session, "_notify", side_effect=lambda *a: notifications.append(a)):
            self._write_state("announce")
            self.assertEqual(session.worker("announce", [], capture), 0)
            self.assertEqual(seen, [False, "/music/afd-master-test.caf"])
            self.assertFalse(marker.exists(), "a finished capture still looks open")

            self._write_state("announce")
            self.assertEqual(session.worker("announce", [], fail), int(contracts.Exit.CAPTURE_FAILED))
            self.assertFalse(marker.exists())

        self.assertEqual(notifications, [("afd", "saved /music/take.flac"), ("afd", "the recorder died")])

    def test_worker_preserves_afd_error_code_and_message(self) -> None:
        state = self._write_state("worker-error")
        result_path = Path(state["result"])

        def execute(arguments, on_open):
            raise contracts.CaptureFailed("recorder exited")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = session.worker("worker-error", [], execute)

        self.assertEqual(code, int(contracts.Exit.CAPTURE_FAILED))
        self.assertEqual(out.getvalue(), "")
        self.assertIsNone(session._load_state())
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], int(contracts.Exit.CAPTURE_FAILED))
        self.assertEqual(result["message"], "recorder exited")
        self.assertEqual(result["outputs"], [])

    def test_worker_maps_unexpected_errors_to_failure(self) -> None:
        state = self._write_state("worker-bug")
        result_path = Path(state["result"])

        def execute(arguments, on_open):
            raise RuntimeError("boom")

        code = session.worker("worker-bug", [], execute)

        self.assertEqual(code, int(contracts.Exit.FAILURE))
        self.assertIsNone(session._load_state())
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], int(contracts.Exit.FAILURE))
        self.assertIn("RuntimeError: boom", result["message"])

    # --- process identity ----------------------------------------------------------------

    def test_process_identity_rejects_pid_reuse_and_zombies(self) -> None:
        proc = self.runtime / "proc"
        self._write_stat(proc, 7001, "S", "111", comm="python ) with parens")

        self.assertEqual(session._process_start_time(7001, proc), "111")
        self.assertTrue(session._identity_alive(7001, "111", proc))
        self.assertFalse(session._identity_alive(7001, "222", proc))
        self.assertFalse(session._identity_alive(7002, "111", proc))

        self._write_stat(proc, 7001, "Z", "111")
        self.assertIsNone(session._process_start_time(7001, proc))
        self.assertFalse(session._identity_alive(7001, "111", proc))

    def test_process_identity_reads_the_real_current_process(self) -> None:
        pid = os.getpid()
        start = session._process_start_time(pid)
        self.assertIsNotNone(start)
        self.assertTrue(session._identity_alive(pid, start))
        self.assertFalse(session._identity_alive(pid, "not-the-start"))


if __name__ == "__main__":
    unittest.main()
