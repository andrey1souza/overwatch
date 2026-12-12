"""The daemon counts each watcher's timeout from the first work it sees, whichever client asks, and publishes it once."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

import paths
import client
import daemon
from daemons import eventually, pause, timed
from running import TimedOut, timed_out_report
from watching import Watching, is_work

assert str(paths.ROOT / "engine") in sys.path, f"{paths.ROOT / 'engine'} is not on sys.path {sys.path}; paths puts engine/ there so daemon imports by name"

HANG = """
    import time
    while True:
        print("still building", flush=True)
        time.sleep(0.1)
    """
PASS_THEN_IDLE = """
    import time
    time.sleep(0.6)
    print("RESULT: PASS", flush=True)
    time.sleep(60)
    """
PASS_THEN_TWO_BUILDS_OF_OUTPUT = """
    import time
    print("RESULT: PASS", flush=True)
    time.sleep(1.5)
    print("compiling", flush=True)
    time.sleep(1.5)
    print("compiling again", flush=True)
    time.sleep(60)
    """
COMPILE_THEN_PASS = """
    import time
    print("compiling", flush=True)
    time.sleep(1.0)
    print("RESULT: PASS", flush=True)
    time.sleep(60)
    """
SECOND_TIMEOUT_BY = 5.6
PAST_TIMEOUT = 2.5


class DaemonClockTests(unittest.TestCase):
    def setUp(self) -> None:
        """A git project whose .overwatch.json runs a watcher the test names, with only that watcher, and a short
        private data directory, since a Unix socket's path is limited to about a hundred bytes."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = (Path(self.temporary.name) / "project").resolve()
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.data = Path(tempfile.mkdtemp(dir="/tmp", prefix="ow")).resolve()
        self.addCleanup(shutil.rmtree, self.data)

    def watching(self, source: str, timeout: float) -> None:
        """Makes source, a Python script, the project's watch command, with the given timeout."""
        script = Path(self.temporary.name) / "watch.py"
        script.write_text(textwrap.dedent(source))
        override = {"name": "fixture", "argv": [sys.executable, str(script)], "summary": "^RESULT:.*$", "failed": "FAIL",
                    "timeout": timeout, "watchers": {"zanity": {"enabled": False}, "git": {"enabled": False}}}
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert json.loads((self.project / ".overwatch.json").read_text())["timeout"] == timeout, f"the override lost its timeout {timeout}"

    def serving(self) -> None:
        """A daemon for the project on a thread of the test's, once its socket answers."""
        threading.Thread(target=daemon.serve, args=(self.project, self.data, 30), daemon=True).start()
        eventually(lambda: Path(client.socket_path(self.project, self.data)).exists(), bool)

    def generation(self) -> int:
        """How many reports the daemon's watchers have published, as a follower is told."""
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": 0, "wait": 0.2})
        assert isinstance(reply.get("generation"), int), f"the daemon gave no generation in {reply!r}"
        return reply["generation"]

    def summaries(self, op: str) -> list[str]:
        return [report.summary for report in daemon.latest(self.project, self.data, op)]

    def release(self, path: Path) -> None:
        """Lets the watch command that waits for path exit."""
        path.touch()
        assert path.is_file(), f"{path} was not made"

    def change_unwatched_file(self) -> None:
        """Changes a file the watch command does not read."""
        (self.project / "unwatched.txt").write_text("changed")
        assert (self.project / "unwatched.txt").is_file(), "the unwatched file was not written"

    def test_a_hung_watch_command_gets_one_published_timeout_that_every_request_reads(self) -> None:
        self.watching(HANG, timeout=2)
        self.serving()
        self.assertEqual(self.generation(), 0)
        first = self.summaries("settled")
        second, seconds = timed(lambda: self.summaries("settled"))
        self.assertLess(seconds, 1.0)
        self.assertEqual((first, second), (["timed out after 2s"], ["timed out after 2s"]))
        self.assertEqual(self.generation(), 1)

    def test_a_change_during_a_build_does_not_restart_its_timeout_clock(self) -> None:
        self.watching(PASS_THEN_TWO_BUILDS_OF_OUTPUT, timeout=3)
        _, seconds = timed(lambda: (self.serving(), eventually(self.generation, lambda generation: generation == 2, seconds=8)))
        self.assertLess(seconds, SECOND_TIMEOUT_BY)
        self.assertEqual(self.summaries("latest"), ["timed out after 3s"])

    def test_a_change_that_starts_no_work_starts_no_timeout_clock(self) -> None:
        self.watching(PASS_THEN_IDLE, timeout=2)
        self.serving()
        eventually(self.generation, lambda generation: generation == 1)
        self.change_unwatched_file()
        pause(PAST_TIMEOUT)
        self.assertEqual((self.generation(), self.summaries("latest")), (1, ["RESULT: PASS"]))

    def test_a_build_report_ends_the_timeout_clock(self) -> None:
        self.watching(COMPILE_THEN_PASS, timeout=2)
        self.serving()
        eventually(self.generation, lambda generation: generation == 1)
        pause(PAST_TIMEOUT)
        self.assertEqual((self.generation(), self.summaries("latest")), (1, ["RESULT: PASS"]))

    def test_a_report_that_overtakes_a_sample_starts_no_clock_for_the_next_one(self) -> None:
        watcher = {"name": "fixture", "argv": ["true"], "summary": "^RESULT:.*$", "failed": "FAIL"}
        watching = Watching(watcher, self.project)
        report = timed_out_report(watcher, "true", TimedOut("true", 1, ""))
        readings = iter([(0, "100 0:00.00"), (1, "100 0:00.00"), (1, "100 0:00.00")])

        def activity() -> tuple[int, str]:
            reading = next(readings)
            if reading[0] == 0:
                watching.publish(report)
            return reading

        watching.activity = activity
        watching.seen = (0, "100 0:00.00")
        for now in (1.0, 2.0, 3.0):
            watching.sample(now)
        self.assertEqual((watching.busy, watching.published()), (False, 1))

    def test_a_command_that_exits_with_no_report_after_its_timeout_leaves_the_timeout_standing(self) -> None:
        release = Path(self.temporary.name) / "release"
        self.watching(f"""
            import time
            from pathlib import Path
            print("busy", flush=True)
            while not Path({str(release)!r}).exists():
                time.sleep(0.05)
            """, timeout=1)
        self.serving()
        eventually(self.generation, lambda generation: generation == 1, seconds=8)
        self.release(release)
        pause(1.0)
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": 0, "wait": daemon.FOLLOW_SECONDS})
        self.assertEqual(([report["summary"] for report in reply["reports"]], reply["generation"]), (["timed out after 1s"], 1))

    def test_one_tick_of_polling_is_not_work_but_output_or_a_process_or_real_cpu_is(self) -> None:
        idle = (3, "100 0:01.00 101 0:00.00")
        cases = {"one tick": ((3, "100 0:01.01 101 0:00.00"), False), "output": ((4, idle[1]), True),
                 "new process": ((3, idle[1] + " 102 0:00.00"), True), "ended process": ((3, "100 0:01.00"), True),
                 "real CPU": ((3, "100 0:01.30 101 0:00.00"), True)}
        for name, (after, work) in cases.items():
            with self.subTest(name):
                self.assertEqual(is_work(idle, after), work)
        self.assertFalse(is_work(None, idle))


if __name__ == "__main__":
    unittest.main()
