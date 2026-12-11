"""The daemon runs a project's watchers for as long as clients ask, with one daemon per project."""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

import paths
import daemon
import client
import engine
from daemons import eventually, stop_daemons
from watching import Watching

assert str(paths.ROOT / "engine") in sys.path, f"{paths.ROOT / 'engine'} is not on sys.path {sys.path}; paths puts engine/ there so daemon imports by name"

# The fixture watcher: names its process, fails, then passes once the test lets it, and keeps running.
WATCH = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    Path(sys.argv[1]).write_text(str(os.getpid()))
    print("RESULT: FAIL", flush=True)
    while not Path(sys.argv[2]).exists():
        time.sleep(0.05)
    print("RESULT: PASS", flush=True)
    time.sleep(60)
    """
)


class DaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        """A git project whose .overwatch.json runs the fixture watcher, and a short private data directory, since a
        Unix socket's path is limited to about a hundred bytes."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = (Path(self.temporary.name) / "project").resolve()
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.data = Path(tempfile.mkdtemp(dir="/tmp", prefix="ow")).resolve()
        self.addCleanup(shutil.rmtree, self.data)
        self.pid = Path(self.temporary.name) / "watcher.pid"
        self.fixed = Path(self.temporary.name) / "fixed"
        self.other = Path(self.temporary.name) / "other.py"
        self.result = Path(self.temporary.name) / "result.txt"
        self.parent = Path(self.temporary.name) / "parent.pid"
        script = Path(self.temporary.name) / "watch.py"
        script.write_text(WATCH)
        # The checkers on this machine's PATH are turned off, so the fixture is the project's only watcher.
        override = {"name": "fixture", "argv": [sys.executable, str(script), str(self.pid), str(self.fixed)],
                    "summary": "^RESULT:.*$", "failed": "FAIL",
                    "watchers": {"zanity": {"enabled": False}, "git": {"enabled": False}}}
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert (self.project / ".git").is_dir(), f"git init made no repository in {self.project}"
        assert self.data.is_dir() and not any(self.data.iterdir()), f"data directory {self.data} does not start empty"

    def serving(self, idle: float) -> threading.Thread:
        """A daemon for the project on a thread of the test's, once its socket answers."""
        thread = threading.Thread(target=daemon.serve, args=(self.project, self.data, idle), daemon=True)
        thread.start()
        eventually(lambda: Path(client.socket_path(self.project, self.data)).exists(), bool)
        return thread

    def summaries(self) -> list[str]:
        return [report.summary for report in daemon.latest(self.project, self.data)]

    def will_report(self, result: str) -> None:
        """Sets what a watcher given by watch_with prints as its result, its next time."""
        self.result.write_text(result)

    def let_it_pass(self) -> None:
        """Tells the fixture watcher to print a passing build."""
        self.fixed.touch()

    def watcher_pid(self) -> int:
        """The fixture watcher's process id, once it has started."""
        return int(eventually(lambda: self.pid.read_text() if self.pid.exists() else "", bool))

    def check_parent(self) -> int:
        """The process id of whatever started the check a transient watcher runs, once it has run."""
        return int(eventually(lambda: self.parent.read_text() if self.parent.exists() else "", bool))

    def daemon_pid(self) -> int:
        """The process id the project's daemon wrote into the lock it holds."""
        lock = Path(client.socket_path(self.project, self.data)).with_suffix(".lock")
        return int(eventually(lambda: lock.read_text().strip() if lock.exists() else "", bool))

    def test_latest_follows_the_watch_commands_newest_build(self) -> None:
        self.serving(idle=10)
        self.assertEqual(eventually(self.summaries, lambda value: value == ["RESULT: FAIL"]), ["RESULT: FAIL"])
        self.let_it_pass()
        self.assertEqual(eventually(self.summaries, lambda value: value == ["RESULT: PASS"]), ["RESULT: PASS"])

    def test_a_second_daemon_for_the_project_returns_at_once(self) -> None:
        self.serving(idle=10)
        second = threading.Thread(target=daemon.serve, args=(self.project, self.data, 60), daemon=True)
        second.start()
        second.join(timeout=5)
        self.assertFalse(second.is_alive())
        self.assertEqual(self.summaries(), eventually(self.summaries, lambda value: value == ["RESULT: FAIL"]))

    def test_an_idle_daemon_stops_its_watchers_and_its_socket(self) -> None:
        thread = self.serving(idle=1)
        pid = self.watcher_pid()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(Path(client.socket_path(self.project, self.data)).exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_latest_starts_a_daemon_that_stops_its_watchers_when_killed(self) -> None:
        eventually(self.summaries, lambda value: value == ["RESULT: FAIL"])
        holder, watcher = self.daemon_pid(), self.watcher_pid()
        self.assertNotEqual(holder, os.getpid())
        os.kill(holder, signal.SIGTERM)
        eventually(lambda: self.alive(watcher), lambda alive: not alive)
        eventually(lambda: Path(client.socket_path(self.project, self.data)).exists(), lambda exists: not exists)

    def watch_with(self, source: str) -> None:
        """Makes the project's only watcher run source, a Python script, in place of the fixture watcher."""
        self.other.write_text(textwrap.dedent(source))
        override = json.loads((self.project / ".overwatch.json").read_text())
        override["argv"] = [sys.executable, str(self.other), str(self.result)]
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert override["argv"][1] == str(self.other), f"the override runs {override['argv']}, not {self.other}"

    def override(self, **fields: object) -> None:
        """Changes the project's .overwatch.json fields, as a person editing it mid-session would."""
        override = {**json.loads((self.project / ".overwatch.json").read_text()), **fields}
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert all(override[name] == value for name, value in fields.items()), f"the override {override} lost {fields}"

    def test_changed_follows_each_new_build_and_says_when_none_came(self) -> None:
        self.serving(idle=10)
        generation, reports = daemon.next_reports(self.project, self.data, 0, daemon.FOLLOW_SECONDS)
        self.assertEqual([report.summary for report in reports or []], ["RESULT: FAIL"])
        self.assertEqual(daemon.next_reports(self.project, self.data, generation, wait=0.5), (generation, None))
        self.let_it_pass()
        later, reports = daemon.next_reports(self.project, self.data, generation, daemon.FOLLOW_SECONDS)
        self.assertGreater(later, generation)
        self.assertEqual([report.summary for report in reports or []], ["RESULT: PASS"])

    def test_changed_gives_each_report_its_status_line(self) -> None:
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": 0, "wait": daemon.FOLLOW_SECONDS})
        self.assertEqual(reply.get("statuses"), ["overwatch fixture ✗ RESULT: FAIL"])

    def test_check_runs_a_full_suite_with_no_watch_command_each_time_it_is_asked(self) -> None:
        self.transient(f"""
            from pathlib import Path
            print(Path({str(self.result)!r}).read_text())
            """)
        self.will_report("RESULT: FAIL")
        self.serving(idle=10)
        first = daemon.ask(self.project, self.data, {"op": "check"})
        self.will_report("RESULT: PASS")
        second = daemon.ask(self.project, self.data, {"op": "check"})
        self.assertEqual([report["summary"] for report in first["reports"]], ["RESULT: FAIL"])
        self.assertEqual(second["statuses"], ["overwatch fixture ✓ RESULT: PASS"])

    def test_check_gives_a_watch_commands_settled_build(self) -> None:
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "check"})
        self.assertEqual([report["summary"] for report in reply["reports"]], ["RESULT: FAIL"])

    def test_check_says_why_the_watchers_cannot_be_read(self) -> None:
        self.serving(idle=10)
        self.unreadable_override()
        self.assertIn(".overwatch.json", daemon.ask(self.project, self.data, {"op": "check"}).get("error", ""))

    def test_changed_refuses_a_generation_or_wait_it_cannot_use(self) -> None:
        self.serving(idle=10)
        for request in ({"op": "changed", "since": -1}, {"op": "changed", "since": True},
                        {"op": "changed", "since": 0, "wait": 0}, {"op": "changed", "since": 0, "wait": 3600}):
            with self.subTest(request=request):
                self.assertIn("error", daemon.ask(self.project, self.data, request))

    def test_settled_says_a_watch_command_could_not_start_as_a_direct_run_does(self) -> None:
        self.override(argv=["no-such-watcher-anywhere", "--watch"], timeout=30)
        self.serving(idle=10)
        # Waiting out the timeout would give a timeout report, not this error.
        with self.assertRaisesRegex(daemon.ConfigurationError, "could not start no-such-watcher-anywhere --watch"):
            daemon.latest(self.project, self.data, "settled")

    def test_settled_reports_a_timeout_for_a_watcher_that_never_settles(self) -> None:
        self.watch_with("""
            import time
            while True:
                print("still building", flush=True)
                time.sleep(0.1)
            """)
        self.override(timeout=1)
        self.serving(idle=10)
        [report] = daemon.latest(self.project, self.data, "settled")
        self.assertEqual((report.failed, report.failures, report.summary), (True, ("timeout",), "timed out after 1s"))

    def test_settled_starts_a_watcher_found_since_the_daemon_started(self) -> None:
        self.override(enabled=False)
        self.serving(idle=10)
        self.assertEqual(self.settled(), [])
        self.override(enabled=True)
        self.assertEqual(self.settled(), ["RESULT: FAIL"])

    def settled(self) -> list[str]:
        return [report.summary for report in daemon.latest(self.project, self.data, "settled")]

    def test_settled_waits_for_the_first_build_instead_of_answering_with_none(self) -> None:
        self.watch_with("""
            import time
            time.sleep(1.5)
            print("RESULT: FAIL", flush=True)
            time.sleep(60)
            """)
        self.serving(idle=10)
        self.assertEqual(self.summaries(), [])
        self.assertEqual(self.settled(), ["RESULT: FAIL"])

    def test_settled_after_a_change_gives_the_build_that_followed_it(self) -> None:
        self.serving(idle=10)
        self.assertEqual(self.settled(), ["RESULT: FAIL"])
        self.let_it_pass()
        self.assertEqual(self.settled(), ["RESULT: PASS"])

    def test_settled_runs_an_exited_watch_command_again_and_keeps_its_build(self) -> None:
        self.will_report("FAIL")
        self.watch_with("""
            import sys
            from pathlib import Path
            print("RESULT: " + Path(sys.argv[1]).read_text(), flush=True)
            sys.exit(1)
            """)
        self.serving(idle=10)
        self.assertEqual(self.settled(), ["RESULT: FAIL"])
        self.will_report("PASS")
        self.assertEqual(self.settled(), ["RESULT: PASS"])

    def test_settled_says_why_a_watch_command_that_exited_with_no_build_gave_no_report(self) -> None:
        self.watch_with("""
            print("starting", flush=True)
            """)
        self.override(timeout=60)
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "settled"})
        self.assertIn("gave no matching summary", reply.get("error", ""))

    def test_stopping_a_watcher_mid_output_leaves_its_reading_to_its_own_thread(self) -> None:
        flood = {"name": "flood", "argv": [sys.executable, "-c", "while True: print('x' * 1000, flush=True)"],
                 "summary": "^RESULT:.*$", "failed": "FAIL"}
        for _ in range(20):
            watching = Watching(flood, self.project)
            watching.start()
            eventually(lambda: watching.activity()[0], lambda chunks: chunks > 0)
            watching.stop()
            self.assertFalse(watching.is_running())

    def test_a_watcher_stopped_during_its_full_suite_never_starts_its_watch_command(self) -> None:
        suite = {"name": "suite", "baseline": [sys.executable, "-c", "import time; print('running', flush=True); time.sleep(30)"],
                 "argv": [sys.executable, "-c", f"open({str(self.result)!r}, 'w').write('started')"],
                 "summary": "^RESULT:.*$", "failed": "FAIL"}
        watching = Watching(suite, self.project)
        watching.start()
        eventually(lambda: watching.activity()[0], lambda chunks: chunks > 0)
        watching.stop()
        assert watching.thread is not None, "the watcher was started with no thread"
        watching.thread.join(10)
        self.assertFalse(self.result.exists(), "the watch command ran after the watcher was stopped")

    def follow(self, since: int, wait: float, cwd: Path | None = None) -> dict[str, object]:
        """The daemon's reply to a follow request for session s1, in cwd, the project unless given, after generation
        since, waiting at most wait seconds."""
        event = {**self.event("Follow", cwd), "integration": "claude"}
        reply = daemon.ask(self.project, self.data, {"op": "follow", "event": event, "since": since, "wait": wait})
        assert isinstance(reply, dict), f"the daemon replied {reply!r} to follow, not an object"
        return reply

    def test_follow_answers_each_new_result_as_a_hook_would_and_says_when_none_came(self) -> None:
        self.serving(idle=10)
        failing = self.follow(0, daemon.FOLLOW_SECONDS)
        self.assertIn("fixture ✗ RESULT: FAIL", failing["output"]["overwatch"]["status"])
        self.assertEqual(self.follow(failing["generation"], 0.5), {"generation": failing["generation"], "unchanged": True})
        self.let_it_pass()
        passing = self.follow(failing["generation"], daemon.FOLLOW_SECONDS)
        self.assertIn("fixture ✓ RESULT: PASS", passing["output"]["overwatch"]["status"])
        self.assertGreater(passing["generation"], failing["generation"])

    def test_follow_and_changed_say_why_when_the_watchers_cannot_be_read(self) -> None:
        self.serving(idle=10)
        generation = self.follow(0, daemon.FOLLOW_SECONDS)["generation"]
        self.unreadable_override()
        self.assertIn(".overwatch.json", self.follow(generation, 0.5).get("error", ""))
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": generation, "wait": 0.5})
        self.assertIn(".overwatch.json", reply.get("error", ""))

    def test_follow_refuses_an_event_from_outside_the_daemons_project(self) -> None:
        self.serving(idle=10)
        self.assertIn("error", self.follow(0, 0.5, self.data))

    def http(self, request: bytes) -> tuple[bytes, dict[str, str], bytes]:
        """The status line, headers and body the project's daemon answers request with, raw HTTP sent over its socket."""
        path = client.socket_path(self.project, self.data)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(path)
            connection.sendall(request)
            answer = connection.makefile("rb").read()
        head, _, body = answer.partition(b"\r\n\r\n")
        status, *lines = head.split(b"\r\n")
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.decode().partition(":") for line in lines)}
        assert status.startswith(b"HTTP/1.1 "), f"the daemon answered {answer[:60]!r}, not HTTP"
        return status, headers, body

    def test_a_request_over_http_is_answered_over_http(self) -> None:
        self.serving(idle=10)
        body = json.dumps({"op": "latest"}).encode()
        status, headers, reply = self.http(b"POST / HTTP/1.1\r\nHost: overwatch\r\nContent-Type: application/json\r\n"
                                           + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        self.assertEqual((status, headers["content-type"], int(headers["content-length"])), (b"HTTP/1.1 200 OK", "application/json", len(reply)))
        self.assertIn("reports", json.loads(reply))

    def test_an_http_request_with_no_json_body_is_refused_as_a_bad_request(self) -> None:
        self.serving(idle=10)
        status, _, reply = self.http(b"POST / HTTP/1.1\r\nHost: overwatch\r\nContent-Length: 3\r\n\r\nnot")
        self.assertEqual(status, b"HTTP/1.1 400 Bad Request")
        self.assertIn("error", json.loads(reply))

    def test_connect_names_the_project_and_the_socket_of_its_running_daemon(self) -> None:
        self.addCleanup(stop_daemons, self.data)
        found = json.loads(self.connect(self.project))
        self.assertEqual(found, {"project": str(self.project), "socket": client.socket_path(self.project, self.data)})
        self.assertIn("reports", daemon.ask(self.project, self.data, {"op": "latest"}))

    def test_connect_names_nothing_outside_a_git_repository(self) -> None:
        self.assertEqual(json.loads(self.connect(self.data)), {})

    def test_connect_says_why_it_cannot_use_a_data_directory(self) -> None:
        reply = json.loads(self.connect(self.project, "relative"))
        self.assertIn("not an absolute path", reply["error"])

    def connect(self, cwd: Path, data: str | None = None) -> str:
        """What daemon.py connect prints for cwd, with data as its data directory, the test's unless given."""
        script = paths.ROOT / "engine" / "daemon.py"
        result = subprocess.run([sys.executable, str(script), "connect", str(cwd), "--data", data or str(self.data)],
                                capture_output=True, text=True, timeout=30, check=True)
        assert result.stdout.endswith("\n"), f"daemon.py connect printed {result.stdout!r}, not a line"
        return result.stdout

    def event(self, name: str, cwd: Path | None = None) -> dict[str, object]:
        """A hook event of this name from session s1 in cwd, the project unless given, as a host sends it."""
        event = {"hook_event_name": name, "session_id": "s1", "cwd": str(cwd or self.project)}
        assert event["cwd"], f"event {name} has no cwd; give it the project's directory"
        return event

    def unreadable_override(self) -> None:
        """Makes the project's .overwatch.json something no JSON reader can read, as a half-saved edit would."""
        (self.project / ".overwatch.json").write_text("not json")
        assert (self.project / ".overwatch.json").read_text() == "not json", "the override was not replaced"

    def transient(self, source: str) -> None:
        """Makes the project's only watcher a full suite with no watch command, running source, a Python script."""
        override = json.loads((self.project / ".overwatch.json").read_text())
        del override["argv"]
        override["baseline"] = [sys.executable, "-c", textwrap.dedent(source)]
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert "argv" not in override, f"the override {override} still has a watch command"

    def saved_summaries(self) -> list[str]:
        """The summaries of the reports the session's saved state holds."""
        event = engine.Event("SessionStart", "s1", str(self.project), "", None)
        with engine.locked(engine.state_path(event, self.project, self.data), self.data) as session:
            return [report.summary for report in engine.load_state(session).reports]

    def test_an_event_is_answered_from_the_daemons_own_watchers(self) -> None:
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "event", "event": self.event("SessionStart")})
        self.assertIsInstance(reply.get("output"), dict)
        self.assertEqual(self.saved_summaries(), ["RESULT: FAIL"])

    def test_an_event_from_outside_the_daemons_project_is_refused(self) -> None:
        self.serving(idle=10)
        elsewhere = Path(self.temporary.name).resolve()
        reply = daemon.ask(self.project, self.data, {"op": "event", "event": self.event("SessionStart", elsewhere)})
        self.assertIn(str(elsewhere), reply.get("error", ""))

    def test_an_unreadable_event_is_refused_with_why(self) -> None:
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "event", "event": {**self.event("SessionStart"), "session_id": 5}})
        self.assertIn("session_id", reply.get("error", ""))

    def test_a_project_whose_override_cannot_be_read_still_gets_a_daemon_that_says_why(self) -> None:
        self.unreadable_override()
        self.serving(idle=10)
        reply = daemon.ask(self.project, self.data, {"op": "event", "event": self.event("Stop")})
        self.assertIn(".overwatch.json", reply["output"].get("systemMessage", ""))

    def test_a_daemon_answering_an_event_does_not_stop_for_want_of_clients(self) -> None:
        self.transient("""
            import time
            time.sleep(2)
            print("RESULT: PASS", flush=True)
            """)
        thread = self.serving(idle=1)
        reply = daemon.ask(self.project, self.data, {"op": "event", "event": self.event("SessionStart")})
        self.assertIsInstance(reply.get("output"), dict)
        self.assertTrue(thread.is_alive())

    def test_the_client_hands_a_hook_event_to_the_daemon(self) -> None:
        self.transient(f"""
            import os
            from pathlib import Path
            Path({str(self.parent)!r}).write_text(str(os.getppid()))
            print("RESULT: PASS", flush=True)
            """)
        self.addCleanup(stop_daemons, self.data)
        output = client.answer(self.event("SessionStart"), str(self.data))
        self.assertNotIn("systemMessage", output)
        self.assertEqual(self.check_parent(), self.daemon_pid())
        self.assertNotEqual(self.daemon_pid(), os.getpid())

    @staticmethod
    def alive(pid: int) -> bool:
        """Whether a process with this id still runs."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True


if __name__ == "__main__":
    unittest.main()
