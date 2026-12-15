"""The daemon counts each watcher's timeout from the launch of its watch command, or from the first work it sees after a build once a file has changed, whichever client asks, and publishes it once."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

import paths
import daemon
from daemon_case import DaemonCase
from daemons import eventually, pause, timed
from running import TimedOut, timed_out_report
from watching import FINGERPRINT_GAP_SECONDS, Watching, cpu_clock, is_work

assert str(paths.ROOT / "engine") in sys.path, f"{paths.ROOT / 'engine'} is not on sys.path {sys.path}; paths puts engine/ there so daemon imports by name"

SILENT = """
    import time
    time.sleep(60)
    """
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
    open("edited.txt", "w").write("x")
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
PAST_SAMPLE = 1.0
LINUX = os.path.exists("/proc/self/stat")
CPU_TOLERANCE = 0.5
STUB_SETTLE = 0.2
STUB_TIMEOUT = 1.0
STUB_LATE_CHECKS = 200
LOCK_WAIT = 0.5
HEARTBEAT_TICK = 0.2
HEARTBEAT_TICKS = 20
SILENT_LIMIT = 2
RESTART_LIMIT = 3
BEFORE_RESTART = 1.5
BEFORE_FRESH_LIMIT = 2.0
LIMIT_SLACK = 1.0
REBUILD_LIMIT = 2
BEFORE_REBUILD = 1.5
PAST_FALSE_TIMEOUT = 4.0


class LateWatcher:
    """A watcher that keeps working and publishes its timeout only after many looks, as one whose clock started late."""

    def __init__(self) -> None:
        self.watcher = {"name": "late", "timeout": STUB_TIMEOUT, "settle": STUB_SETTLE}
        self.looks = 0

    def activity(self) -> tuple[int, str]:
        self.looks += 1
        return self.looks, ""

    def latest(self) -> str:
        return "report"

    def has_timed_out(self) -> bool:
        return self.looks >= STUB_LATE_CHECKS

    def cannot_start(self) -> None:
        return None

    def gave_no_report(self) -> None:
        return None


class ExitedCommand:
    """A command that has ended: it has a process id and an exit code."""
    pid = 1

    def poll(self) -> int:
        return 0


class DaemonClockTests(DaemonCase):
    def watching(self, source: str, timeout: float) -> None:
        """Makes source, a Python script, the project's watch command, with the given timeout."""
        script = Path(self.temporary.name) / "clock.py"
        script.write_text(textwrap.dedent(source))
        self.override(argv=[sys.executable, str(script)], timeout=timeout)
        assert json.loads((self.project / ".overwatch.json").read_text())["timeout"] == timeout, f"the override lost its timeout {timeout}"

    def generation(self) -> int:
        """How many reports the daemon's watchers have published, as a follower is told."""
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": 0, "wait": 0.2})
        assert isinstance(reply.get("generation"), int), f"the daemon gave no generation in {reply!r}"
        return reply["generation"]

    def release(self, path: Path) -> None:
        """Lets the watch command that waits for path exit."""
        path.touch()
        assert path.is_file(), f"{path} was not made"

    def without_ps(self) -> None:
        """Leaves ps off the PATH until the test ends, as a minimal image does."""
        before = os.environ["PATH"]
        os.environ["PATH"] = ""
        self.addCleanup(os.environ.__setitem__, "PATH", before)
        assert os.environ["PATH"] == "", "the PATH was not emptied"

    def change_unwatched_file(self) -> None:
        """Changes a file the watch command does not read."""
        (self.project / "unwatched.txt").write_text("changed")
        assert (self.project / "unwatched.txt").is_file(), "the unwatched file was not written"

    def test_a_hung_watch_command_gets_one_published_timeout_that_every_request_reads(self) -> None:
        self.watching(HANG, timeout=2)
        self.serving(30)
        self.assertEqual(self.generation(), 0)
        first = self.settled()
        second, seconds = timed(lambda: self.settled())
        self.assertLess(seconds, 1.0)
        self.assertEqual((first, second), (["timed out after 2s"], ["timed out after 2s"]))
        self.assertEqual(self.generation(), 1)

    def test_a_change_during_a_build_does_not_restart_its_timeout_clock(self) -> None:
        self.watching(PASS_THEN_TWO_BUILDS_OF_OUTPUT, timeout=3)
        _, seconds = timed(lambda: (self.serving(30), eventually(self.generation, lambda generation: generation == 2, seconds=8)))
        self.assertLess(seconds, SECOND_TIMEOUT_BY)
        self.assertEqual(self.summaries(), ["timed out after 3s"])

    def test_a_change_that_starts_no_work_starts_no_timeout_clock(self) -> None:
        self.watching(PASS_THEN_IDLE, timeout=2)
        self.serving(30)
        eventually(self.generation, lambda generation: generation == 1)
        self.change_unwatched_file()
        pause(PAST_TIMEOUT)
        self.assertEqual((self.generation(), self.summaries()), (1, ["RESULT: PASS"]))

    def test_a_build_report_ends_the_timeout_clock(self) -> None:
        self.watching(COMPILE_THEN_PASS, timeout=2)
        self.serving(30)
        eventually(self.generation, lambda generation: generation == 1)
        pause(PAST_TIMEOUT)
        self.assertEqual((self.generation(), self.summaries()), (1, ["RESULT: PASS"]))

    def test_a_command_that_exits_with_no_report_after_its_timeout_leaves_the_timeout_standing(self) -> None:
        release = Path(self.temporary.name) / "release"
        self.watching(f"""
            import time
            from pathlib import Path
            print("busy", flush=True)
            while not Path({str(release)!r}).exists():
                time.sleep(0.05)
            """, timeout=1)
        self.serving(30)
        eventually(self.generation, lambda generation: generation == 1, seconds=8)
        self.release(release)
        pause(1.0)
        reply = daemon.ask(self.project, self.data, {"op": "changed", "since": 0, "wait": daemon.FOLLOW_SECONDS})
        self.assertEqual(([report["summary"] for report in reply["reports"]], reply["generation"]), (["timed out after 1s"], 1))

    def test_a_sampler_that_fails_makes_every_request_say_so(self) -> None:
        self.watching(PASS_THEN_IDLE, timeout=60)
        self.without_ps()
        self.serving(30)
        pause(PAST_SAMPLE)
        for request in ({"op": "latest"}, {"op": "settled"}, {"op": "changed", "since": 0, "wait": 0.5}, {"op": "check"},
                        {"op": "event", "event": {}}, {"op": "follow", "event": {}, "since": 0, "wait": 0.5}, {"op": "other"}):
            with self.subTest(request=request):
                self.assertRegex(daemon.ask(self.project, self.data, request)["error"], r"^the daemon stopped timing checks: .*ps")

    def test_a_silent_hang_gets_one_timeout_within_its_limit_that_two_clients_read(self) -> None:
        self.watching(SILENT, timeout=SILENT_LIMIT)
        first, seconds = timed(lambda: (self.serving(30), self.settled())[1])
        second = self.summaries()
        self.assertEqual((first, second, self.generation()), (["timed out after 2s"], ["timed out after 2s"], 1))
        self.assertGreaterEqual(seconds, SILENT_LIMIT)
        self.assertLess(seconds, SILENT_LIMIT + LIMIT_SLACK)

    def rebuilt(self, edit: bool) -> tuple[list[str], int]:
        """The reports and their count after a watch command prints a second PASS at once, whether or not a file in the
        project changed first, and then prints one heartbeat."""
        trigger = Path(self.temporary.name) / "trigger"
        self.watching(f"""
            import time
            from pathlib import Path
            trigger = Path({str(trigger)!r})
            print("RESULT: PASS", flush=True)
            while not trigger.exists():
                time.sleep(0.02)
            print("RESULT: PASS", flush=True)
            time.sleep(1.0)
            print("heartbeat", flush=True)
            time.sleep(60)
            """, timeout=REBUILD_LIMIT)
        self.serving(30)
        pause(BEFORE_REBUILD)
        if edit:
            (self.project / "edit.txt").write_text("edit")
        trigger.touch()
        pause(PAST_FALSE_TIMEOUT)
        return self.summaries(), self.generation()

    def test_a_heartbeat_after_a_fast_rebuild_of_a_file_change_starts_no_clock(self) -> None:
        self.assertEqual(self.rebuilt(edit=True), (["RESULT: PASS"], 2))

    def test_a_heartbeat_after_a_rebuild_with_no_file_change_starts_no_clock(self) -> None:
        self.assertEqual(self.rebuilt(edit=False), (["RESULT: PASS"], 2))

    def test_a_watcher_restarted_on_a_settings_change_starts_with_a_fresh_clock(self) -> None:
        def after_restart() -> None:
            pause(BEFORE_FRESH_LIMIT)
            self.assertEqual(self.generation(), 0)
            eventually(self.generation, lambda generation: generation == 1, seconds=RESTART_LIMIT)

        self.watching(SILENT, timeout=RESTART_LIMIT)
        self.serving(30)
        pause(BEFORE_RESTART)
        self.override(settle=SILENT_LIMIT)
        _, seconds = timed(lambda: (self.generation(), after_restart()))
        self.assertGreaterEqual(seconds, RESTART_LIMIT)
        self.assertEqual(self.summaries(), ["timed out after 3s"])


class WatchingClockTests(unittest.TestCase):
    def setUp(self) -> None:
        """A directory for a watcher to run in, and one for a daemon's data, with no daemon running."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        assert self.project.is_dir(), f"{self.project} is not a directory"

    def wait_for(self, watcher: LateWatcher) -> None:
        """Waits as a client's request does, from now, until watcher settles or the wait's bound passes."""
        daemon.Daemon(self.project, self.project).wait_until_settled([watcher], time.monotonic())

    def sampled(self, steps: list[tuple[float, bool]]) -> Watching:
        """A watcher with a two second timeout, begun at 0, after a sample at each time, with output at those marked and
        the project's files changed at those with a third value."""
        watcher = {"name": "fixture", "argv": ["fixture"], "summary": "^RESULT:.*$", "failed": "FAIL", "timeout": 2}
        watching = Watching(watcher, self.project)
        chunks, files = [0], [0]
        watching.activity = lambda: (chunks[0], "")
        watching.tree = lambda: str(files[0])
        watching.begin(0.0, watching.tree())
        for now, output, *edit in steps:
            chunks[0] += output
            files[0] += bool(edit)
            watching.sample(now)
        return watching

    def process_seconds(self) -> float:
        """The CPU time this process has used, as Python counts it."""
        return time.process_time()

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

    def test_a_sample_publishes_no_timeout_for_a_command_that_has_exited_before_follow_clears_busy(self) -> None:
        watching = self.sampled([])
        watching.process, watching.thread = ExitedCommand(), threading.current_thread()
        self.assertEqual((watching.busy, watching.exited()), (True, True))
        watching.sample(PAST_TIMEOUT)
        self.assertEqual((watching.published(), watching.has_timed_out()), (0, False))

    def test_a_sample_taken_before_a_build_began_counts_no_time_for_it(self) -> None:
        watching = self.sampled([])
        watching.begin(PAST_SAMPLE, watching.tree())
        watching.sample(PAST_SAMPLE / 2)
        self.assertEqual((watching.busy, watching.elapsed, watching.published()), (True, 0.0, 0))

    def test_a_build_that_begins_after_a_timeout_replaces_the_timeout_as_the_report_to_wait_out(self) -> None:
        watching = self.sampled([(PAST_TIMEOUT, False), (PAST_TIMEOUT + PAST_SAMPLE, True, True)])
        self.assertEqual((watching.busy, watching.has_timed_out()), (True, False))

    def test_a_watcher_whose_timeout_comes_after_the_longest_timeout_does_not_break_the_wait(self) -> None:
        late = LateWatcher()
        self.wait_for(late)
        self.assertGreater(late.looks, 0)

    def test_ps_time_is_kept_when_proc_has_no_such_process(self) -> None:
        self.assertEqual(cpu_clock("999999999", "00:00:07"), "00:00:07")

    @unittest.skipUnless(LINUX, "only Linux has /proc/<pid>/stat")

    def test_cpu_time_is_read_from_proc_to_the_tick(self) -> None:
        clock = cpu_clock(str(os.getpid()), "00:00:00")
        self.assertRegex(clock, r"^\d+\.\d\d$")
        self.assertLess(abs(float(clock) - self.process_seconds()), CPU_TOLERANCE)

    def test_a_second_hang_after_a_quiet_gap_publishes_a_second_timeout(self) -> None:
        watching = self.sampled([(0.0, False), (1.0, False), (2.0, False), (3.0, False), (4.0, True, True), (5.0, False), (6.0, False)])
        self.assertEqual((watching.published(), watching.has_timed_out()), (2, True))

    def test_a_hang_that_prints_now_and_then_publishes_one_timeout(self) -> None:
        watching = self.sampled([(0.0, False), (1.0, False), (2.0, False), (3.0, True), (4.0, False), (5.0, True), (6.0, False), (7.0, True)])
        self.assertEqual(watching.published(), 1)

    def test_output_after_a_report_starts_no_clock_while_the_files_stay_as_they_were(self) -> None:
        watching = self.sampled([])
        watching.publish(timed_out_report(watching.watcher, "fixture", TimedOut("fixture", 1, "")))
        for second in range(1, 6):
            watching.activity = lambda output=second: (output, "")
            watching.sample(float(second))
        self.assertEqual((watching.busy, watching.published()), (False, 1))

    def lock_is_free(self, watching: Watching) -> bool:
        """Whether another thread can take the watcher's lock now."""
        taken: list[bool] = []

        def attempt() -> None:
            taken.append(watching.lock.acquire(timeout=LOCK_WAIT))
            if taken[0]:
                watching.lock.release()

        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join()
        return taken[0]

    def test_the_project_files_are_read_with_no_lock_held(self) -> None:
        watcher = {"name": "fixture", "argv": [sys.executable, "-c", "print('RESULT: PASS')"], "summary": "^RESULT:.*$", "failed": "FAIL"}
        watching = Watching(watcher, self.project)
        free: list[bool] = []
        watching.tree = lambda: free.append(self.lock_is_free(watching)) or "files"
        watching.thread = threading.current_thread()
        watching.follow(watcher["argv"])
        watching.process = None
        watching.publish(timed_out_report(watcher, "fixture", TimedOut("fixture", 1, "")))
        for tick in (1, 2):
            watching.activity = lambda output=tick: (output, "")
            watching.sample(float(tick))
        self.assertEqual(free, [True, True, True])

    def test_heartbeat_output_with_no_file_change_reads_the_files_once_in_a_while(self) -> None:
        reads: list[str] = []
        watching = self.sampled([])
        watching.tree = lambda: reads.append("read") or "0"
        watching.publish(timed_out_report(watching.watcher, "fixture", TimedOut("fixture", 1, "")))
        for tick in range(1, HEARTBEAT_TICKS + 1):
            watching.activity = lambda output=tick: (output, "")
            watching.sample(tick * HEARTBEAT_TICK)
        self.assertLessEqual(len(reads), 1 + int(HEARTBEAT_TICKS * HEARTBEAT_TICK / FINGERPRINT_GAP_SECONDS))
        self.assertEqual((watching.busy, watching.published()), (False, 1))

    def test_output_after_an_edit_during_a_build_and_its_report_starts_a_clock(self) -> None:
        files = [0]
        watching = self.sampled([])
        watching.tree = lambda: str(files[0])
        files[0] += 1
        watching.publish(timed_out_report(watching.watcher, "fixture", TimedOut("fixture", 1, "")))
        watching.activity = lambda: (1, "")
        watching.sample(1.0)
        watching.activity = lambda: (2, "")
        watching.sample(2.0)
        self.assertEqual((watching.busy, watching.published()), (True, 1))

    def test_a_hang_that_keeps_printing_publishes_one_timeout(self) -> None:
        watching = self.sampled([(0.0, False), *[(float(second), True) for second in range(1, 11)]])
        self.assertEqual((watching.published(), watching.has_timed_out()), (1, True))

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
