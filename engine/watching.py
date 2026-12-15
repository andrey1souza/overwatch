"""One watcher's commands as the daemon runs them: its full suite, then its watch command, read on a thread of its
own, with the latest complete report they printed and what a client needs to tell whether it is still at work.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import os
import signal
from pathlib import Path
import subprocess
import threading
import time

from discovery import ConfigurationError, Watcher, key_of, seconds_of, subproject
from reading import command_line, last_build, read_report
from records import Report
from running import COMMAND_TIMEOUT, TERMINATE_GRACE, TimedOut, signal_session, timed_out_report, unmatched
from workspace import fingerprint

READ_CHUNK = 65_536
WORK_CPU_SECONDS = 0.1
FINGERPRINT_GAP_SECONDS = 2.0
SECONDS_PER_DAY = 86_400
PROC_STAT = "/proc/{pid}/stat"
UTIME_FIELD = 11
STIME_FIELD = 12


def cpu_clock(pid: str, clock: str) -> str:
    """The CPU time of process pid in seconds to the clock tick, read from /proc where the kernel has it, since
    procps prints whole seconds; clock, as ps printed it, where it does not."""
    assert pid.isdigit(), f"cpu_clock was given process id {pid!r}; pass the digits ps printed"
    try:
        fields = Path(PROC_STAT.format(pid=pid)).read_text().rpartition(")")[2].split()
    except OSError:
        return clock
    assert len(fields) > STIME_FIELD, f"/proc has {len(fields)} fields for process {pid}; it has at least {STIME_FIELD + 1} after the name"
    return f"{(int(fields[UTIME_FIELD]) + int(fields[STIME_FIELD])) / os.sysconf('SC_CLK_TCK'):.2f}"


def cpu_seconds(clock: str) -> float:
    """The CPU time ps prints as clock, as [DD-][[HH:]MM:]SS[.cc], in seconds."""
    days, _, rest = clock.rpartition("-")
    assert rest, f"ps printed CPU time {clock!r}; it prints at least the seconds"
    seconds = 0.0
    for part in rest.split(":"):
        seconds = seconds * 60 + float(part)
    assert seconds >= 0, f"ps printed CPU time {clock!r}; it counts up from 0"
    return seconds + (int(days) * SECONDS_PER_DAY if days else 0)


def processes_of(listing: str) -> dict[str, float]:
    """Each process id in listing, as activity words it, with the CPU time it has used."""
    words = listing.split()
    assert len(words) % 2 == 0, f"ps listed {listing!r}; it prints a process id and a CPU time for each process"
    assert len(set(words[0::2])) == len(words) // 2, f"ps listed a process twice in {listing!r}"
    return {pid: cpu_seconds(clock) for pid, clock in zip(words[0::2], words[1::2])}


def is_work(before: tuple[int, str] | None, after: tuple[int, str]) -> bool:
    """Whether the activity after shows the watcher at work since before: it printed, started or ended a process, or
    its processes gained WORK_CPU_SECONDS of CPU time."""
    assert after[0] >= 0, f"the watcher printed {after[0]} chunks; count up from 0"
    assert before is None or before[0] <= after[0], f"the watcher's chunks went from {before[0]} to {after[0]}; count up"
    if before is None:
        return False
    started, ended = processes_of(before[1]), processes_of(after[1])
    gained = sum(max(0.0, used - started[pid]) for pid, used in ended.items() if pid in started)
    return after[0] != before[0] or started.keys() != ended.keys() or gained >= WORK_CPU_SECONDS


class Watching:
    """One watcher's commands in the project and the latest report they gave, read on a thread of its own."""

    def __init__(self, watcher: Watcher, project: Path) -> None:
        self.watcher = watcher
        self.project = project
        self.stamped: str | None = None
        self.read_at = 0.0
        self.reading = False
        # What the daemon knows this watcher by, among the project's: its name and the directory it runs in.
        self.key = key_of(watcher["name"], watcher.get("dir"))
        self.cwd = subproject(project, watcher.get("dir", ""))
        self.report: Report | None = None
        self.process: subprocess.Popen[bytes] | None = None
        # How many chunks of output the watcher's commands have printed, so a client can tell it is still reporting.
        self.chunks = 0
        # How many reports the watcher has published, so a client following it can ask for the next.
        self.generation = 0
        # Why the watcher's command could not start, which a client is told as the direct run tells it; None once one runs.
        self.failure: str | None = None
        # Why the watcher's command exited with no report, said as the direct run says it; None while it runs or reported.
        self.unreported: str | None = None
        self.thread: threading.Thread | None = None
        self.busy = False
        self.began = 0.0
        self.elapsed = 0.0
        self.seen: tuple[int, str] | None = None
        self.reported = False
        self.working = False
        self.timed_out = False
        # Set by stop, so the watcher's thread starts no command once it is asked to stop.
        self.stopping = False
        self.lock = threading.RLock()
        assert self.cwd.is_dir(), f"{watcher['name']} runs in {self.cwd}, which is not a directory"
        assert watcher.get("argv") or watcher.get("baseline"), f"{watcher['name']} has no command; find_watchers gives each one"

    def run(self) -> None:
        """Runs the full suite, when there is one, to its end, then the watch command, when there is one, until it
        exits or stop ends it."""
        baseline, argv = self.watcher.get("baseline"), self.watcher.get("argv")
        assert baseline or argv, f"{self.watcher['name']} has nothing to run; find_watchers gives each one a command"
        if baseline:
            self.follow(list(baseline))
        if argv and self.cannot_start() is None:
            self.follow(list(argv))
        assert self.stopping or self.cannot_start() is not None or self.process is not None and self.process.poll() is not None, f"{self.watcher['name']} still runs after run returned"

    def start(self) -> None:
        """Runs the watcher's commands on a thread of its own: its full suite and watch command the first time, and
        after that its watch command alone, since a watch command that exited has stopped watching. Its old report
        is dropped, as it no longer covers the files."""
        argv = self.watcher.get("argv")
        assert argv, f"{self.watcher['name']} has no watch command; the daemon runs only watchers with one"
        assert self.thread is None or not self.thread.is_alive(), f"{self.watcher['name']} is started while it runs"
        first = self.thread is None
        with self.lock:
            self.report = None
            self.failure = None
            self.unreported = None
            self.timed_out = False
            self.stopping = False
        self.thread = threading.Thread(target=self.run if first else lambda: self.follow(list(argv)), daemon=True)
        self.thread.start()

    def cannot_start(self) -> str | None:
        """Why the watcher's command could not start, as the direct run says it; None when it started."""
        assert self.lock is not None, f"{self.watcher['name']} has no lock; build it with Watching()"
        with self.lock:
            failure = self.failure
        assert failure is None or failure.startswith("could not start "), f"{self.watcher['name']} failed to start with {failure!r}; set it only in follow, from could not start and the command"
        return failure

    def gave_no_report(self) -> str | None:
        """Why the watcher's command exited without a report, as the direct run says it; None when it reported or runs."""
        assert self.lock is not None, f"{self.watcher['name']} has no lock; build it with Watching()"
        with self.lock:
            unreported, report = self.unreported, self.report
        assert unreported is None or report is None, f"{self.watcher['name']} reported {report} yet says it gave none"
        return unreported

    def is_running(self) -> bool:
        """Whether the watcher's commands still run, so it still watches the files."""
        assert self.thread is not None, f"{self.watcher['name']} was never started; start it before asking"
        alive = self.thread.is_alive()
        with self.lock:
            process = self.process
        # follow waits for its command before its thread ends, so a watcher that stopped running has no live command.
        assert alive or process is None or process.poll() is not None, f"{self.watcher['name']}'s thread ended with its command still running"
        return alive

    def follow(self, argv: list[str]) -> None:
        """Runs argv, taking each complete build it prints as the latest report, and the exit code's verdict when it
        ends having printed none. A build it printed is not replaced by the exit of a run that already reported."""
        assert argv and all(isinstance(part, str) for part in argv), f"{self.watcher['name']} was asked to run {argv!r}; pass its command"
        env = {**os.environ, **self.watcher["env"]} if "env" in self.watcher else None
        tree = self.tree()
        # Started under the lock, so stop either finds the process to end or keeps it from starting at all.
        with self.lock:
            if self.stopping:
                return
            try:
                process = subprocess.Popen(argv, cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, env=env, start_new_session=True)
            except OSError as error:
                self.failure = f"could not start {command_line(argv)}: {error}"
                return
            self.process = process
            self.begin(time.monotonic(), tree)
        assert process.stdout is not None, f"{argv[0]} started without an output pipe; open it with stdout=PIPE"
        output = ""
        reported = False
        while chunk := os.read(process.stdout.fileno(), READ_CHUNK):
            with self.lock:
                self.chunks += 1
            output += chunk.decode(errors="replace")
            lines = output[:output.rfind("\n") + 1]
            report = read_report(self.watcher, lines)
            if report is not None:
                self.publish(report)
                reported = True
                output = last_build(self.watcher, lines)[1] + output[len(lines):]
        code = process.wait()
        # A watch command that exits is run again, so each run closes its pipe rather than leaving it to the collector.
        process.stdout.close()
        with self.lock:
            self.busy = False
        ended = read_report(self.watcher, output, None if reported else code)
        if ended is not None:
            self.publish(ended)
        elif not reported:
            with self.lock:
                if not self.timed_out:
                    self.unreported = unmatched(self.watcher, argv, output)
        assert process.returncode is not None, f"{argv[0]} has no exit code after wait"

    def exited(self) -> bool:
        """Whether the watcher's command has ended, so its ending is no work for a build to time."""
        with self.lock:
            process = self.process
        assert process is None or process.pid > 0, f"{self.watcher['name']} holds a process with no id"
        ended = process is not None and process.poll() is not None
        assert not ended or self.thread is not None, f"{self.watcher['name']} ran a command with no thread to read it"
        return ended

    def tree(self) -> str | None:
        """The fingerprint of the project's files; None when git cannot list them."""
        assert self.project.is_absolute(), f"{self.watcher['name']} watches {self.project}, a relative directory; resolve it"
        try:
            tree = fingerprint(self.project)
        except ConfigurationError:
            return None
        assert tree, f"the project's files at {self.project} have an empty fingerprint; fingerprint gives a digest"
        return tree

    def tree_changed(self, tree: str | None) -> bool:
        """Whether tree, the fingerprint of the project's files, differs from the files when the last clock began or
        the last report that began none came. A tree that could not be read counts as changed, so no clock is withheld
        for want of one."""
        assert tree is None or isinstance(tree, str), f"{self.watcher['name']} was given {tree!r} as the project's files; give a fingerprint or None"
        assert self.stamped is None or isinstance(self.stamped, str), f"{self.watcher['name']} holds {self.stamped!r} as the project's files; keep a fingerprint or None"
        return tree is None or self.stamped is None or tree != self.stamped

    def begin(self, now: float, tree: str | None) -> None:
        """Starts the clock of a build at now, the monotonic time, noting tree, the fingerprint of the project's files
        then, or None when git could not list them. The caller reads the files, so no lock is held while they are read."""
        assert now >= 0, f"{self.watcher['name']} began a build at {now}; the monotonic clock counts up from 0"
        with self.lock:
            self.busy, self.began, self.elapsed, self.stamped = True, now, 0.0, tree
        assert self.busy and self.elapsed == 0.0, f"{self.watcher['name']} began a build with {self.elapsed}s already run"

    def publish(self, report: Report) -> None:
        """Makes report this watcher's latest, ending the build and its clock. A report that came with no clock running,
        as a rebuild that ended before the sampler saw it, notes the project's files as the ones it answers."""
        assert report.name == self.watcher["name"], f"{report.name} was published as {self.watcher['name']}'s report"
        with self.lock:
            clocked = self.busy
        tree = None if clocked else self.tree()
        with self.lock:
            self.report = report
            self.generation += 1
            if not clocked:
                self.stamped = tree
            self.busy, self.reported, self.timed_out = False, True, False
        assert self.report is report, f"{self.watcher['name']} did not keep the report just published"

    def published(self) -> int:
        """How many reports this watcher has published."""
        assert self.lock is not None, f"{self.watcher['name']} has no lock; build it with Watching()"
        with self.lock:
            generation = self.generation
        assert generation >= 0, f"{self.watcher['name']} has published {generation} reports; count up from 0"
        return generation

    def latest(self) -> Report | None:
        """This watcher's latest report; None until its first complete build."""
        assert self.lock is not None, f"{self.watcher['name']} has no lock; build it with Watching()"
        with self.lock:
            report = self.report
        assert report is None or report.name == self.watcher["name"], f"{self.watcher['name']} holds {report.name}'s report"
        return report

    def has_timed_out(self) -> bool:
        """Whether this watcher's latest report is the timeout the daemon published, which a build replaces."""
        with self.lock:
            timed_out = self.timed_out and not self.busy
        assert isinstance(timed_out, bool), f"{self.watcher['name']} holds {timed_out!r} for whether it timed out"
        assert not timed_out or self.latest() is not None, f"{self.watcher['name']} timed out with no report published"
        return timed_out

    def activity(self) -> tuple[int, str]:
        """What changes while this watcher works: the output it has printed, and each process its running command
        started with the CPU time each has used; the same twice over means it did nothing in between."""
        with self.lock:
            chunks, process = self.chunks, self.process
        running = process is not None and process.poll() is None
        # The command leads its own session, so its process group holds every process it started.
        table = subprocess.run(["ps", "-o", "pid=,time=", "-g", str(process.pid)], capture_output=True, text=True).stdout if running else ""
        assert chunks >= 0, f"{self.watcher['name']} counted {chunks} chunks of output; count up from 0"
        rows = [row.split() for row in table.split("\n") if row.strip()]
        processes = " ".join(sorted(f"{pid} {cpu_clock(pid, clock)}" for pid, clock in rows))
        assert running or processes == "", f"{self.watcher['name']} lists processes {processes!r} with no command running"
        return chunks, processes

    def could_begin(self, worked: bool) -> bool:
        """Whether work seen while no build runs may start a clock, whatever the project's files are."""
        with self.lock:
            elapsed = self.elapsed
            could = worked and not self.reported and not (self.timed_out and self.working) and not self.exited()
        assert elapsed >= 0, f"{self.watcher['name']} holds {elapsed}s for a build's run time; it counts up from 0"
        assert isinstance(could, bool), f"{self.watcher['name']} answered {could!r} for whether work may start a clock"
        return could

    def sample(self, now: float) -> None:
        """Takes note of the watcher's activity at now, the monotonic time. Work seen while no build runs and no
        timeout stands starts the clock when the project's files differ from those the last clock began on, or the last
        report came on; later work does not restart it. The files are read at the first sample that could start a clock,
        and after that at most every FINGERPRINT_GAP_SECONDS while such samples go on, never with the lock held. A
        build that runs as long as the watcher's timeout is published once as a timeout report. A sample that a report
        overtook while it read is dropped, since its activity is older than the report."""
        published = self.published()
        activity = self.activity()
        with self.lock:
            eligible = not self.busy and self.could_begin(is_work(self.seen, activity))
            due = eligible and (not self.reading or now - self.read_at >= FINGERPRINT_GAP_SECONDS)
        tree = self.tree() if due else None
        timeout = seconds_of(self.watcher, "timeout", COMMAND_TIMEOUT)
        assert timeout > 0, f"{self.watcher['name']} has timeout {timeout}; give the seconds a build may run"
        with self.lock:
            if self.generation != published:
                return
            worked = is_work(self.seen, activity)
            self.seen = activity
            if self.busy:
                self.elapsed = max(0.0, now - self.began)
                if self.elapsed >= timeout and not self.exited():
                    command = command_line(self.watcher["argv"])
                    self.publish(timed_out_report(self.watcher, command, TimedOut(command, timeout, "")))
                    self.timed_out = True
            elif due and self.could_begin(worked) and self.tree_changed(tree):
                self.begin(now, tree)
            self.reading = eligible
            if due:
                self.read_at = now
            self.reported = False
            self.working = worked
        assert self.elapsed >= 0, f"{self.watcher['name']} has run a build for {self.elapsed}s; count up from 0"

    def stop(self) -> None:
        """Ends the command running now, and every process it started, which share its session, then waits for the
        watcher's thread, which alone reads the command's output, to see it end; killing them all when they outlive
        the grace a check is given to stop."""
        with self.lock:
            self.stopping = True
            process = self.process
        assert process is None or process.pid > 0, f"{self.watcher['name']} holds a process with no id"
        if process is not None and process.poll() is None and self.thread is not None:
            signal_session(process, signal.SIGTERM)
            self.thread.join(TERMINATE_GRACE)
            if self.thread.is_alive():
                signal_session(process, signal.SIGKILL)
                self.thread.join()
        assert process is None or process.poll() is not None, f"{self.watcher['name']} still runs after stop"
