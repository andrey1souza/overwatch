#!/usr/bin/env python3
"""Runs one project's watchers for as long as anyone asks for their reports, and answers on a Unix socket in the data
directory. Every host's adapter is a client: the first to ask starts the daemon, a project only ever has one, and it
exits once no client has asked for a while, stopping its watchers.

A watcher with a watch command runs it for the daemon's life, after its full suite when it has one, and its latest
report is the last complete build the command printed. A watcher with only a full suite is left to the client, which
reruns it after each change.

A watch command rebuilds on its own after each change it cares about, and says nothing of which files a build read,
so a report is never stamped with a version. Instead a client asks for settled reports: the daemon starts again each
watch command that has exited, since it no longer watches, and answers once each watcher's settle time has passed
since the request with no output from it and no change in its processes or their CPU time, and every watcher has a
report. Each watcher's latest report then covers the files as they were when the client asked, given that a watch
command starts reacting to a change within its settle time, and that while it reacts it prints, starts or ends a
process, or uses CPU, unless it has finished inside it. The settle time is SETTLE_SECONDS unless a watcher's settle
setting says. A watcher still working when its timeout passes reports timeout instead, the result model's TimesOut,
and the others answer as they settle.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from discovery import ConfigurationError, find_watchers, key_of, seconds_of
from client import ask, data_root, engine_version, is_outdated, socket_path, try_exclusive
from protocol import FOLLOW_SECONDS, Server, reports_reply, waiting_problem
from engine import Event, answer_event, event_from, followed_output, guarded
from reading import command_line
from records import Report, report_from
from running import COMMAND_TIMEOUT, TimedOut, run_persistent_checks, timed_out_report
from watching import Watching
from workspace import repository_of

# How long a daemon waits for its next client before it stops.
IDLE_SECONDS = 300.0
# How often the daemon looks at how long it has been idle, and how often a changed request looks for a new report.
TICK_SECONDS = 0.2
# How long a watcher must stay inactive before its latest report is taken as covering the files a client asked about,
# unless its settle setting says otherwise: longer than a watch command's own wait between a change and its rebuild,
# which is half a second or less for each one in watchers.json.
SETTLE_SECONDS = 1.0




class Daemon:
    """The watchers of one project, the data directory its sessions' state is kept in, when a client last asked
    about them, and how many requests it is answering now."""

    def __init__(self, project: Path, root: Path) -> None:
        assert project.is_dir(), f"the daemon was given {project}, which is not a project directory"
        assert root.is_absolute() and root.is_dir(), f"the daemon was given data directory {root}; pass what data_root returned"
        self.project = project
        self.root = root
        # Each reply gives it, so a client of a newer release can tell this daemon is outdated and replace it.
        self.version = engine_version()
        # Found when serving starts, by discover, so a project whose watchers cannot be read still gets a daemon.
        self.watchings: list[Watching] = []
        self.asked = time.monotonic()
        self.open = 0
        # Requests are answered on threads of their own, so they count themselves in and out under this lock.
        self.counting = threading.Lock()
        # Clients ask on threads of their own, so one search for watchers runs at a time and adds each once.
        self.finding = threading.Lock()
        keys = {key_of(each.watcher["name"], each.watcher.get("dir")) for each in self.watchings}
        assert len(keys) == len(self.watchings), f"{project} gave the same watcher twice; find_watchers gives each once"

    def answer(self, request: dict[str, object]) -> dict[str, object]:
        """The reply to one client request: {"op": "latest"} gives every watcher's latest report,
        {"op": "settled"} gives them once they cover the files as they were when it was asked,
        {"op": "changed", "since": N} gives them once settled after the watchers have published more than N reports,
        {"op": "check"} gives every check's report as of now, running each full suite with no watch command again,
        and {"op": "event", "event": E} gives the hook output for E, a host's hook event in the project. A reply with
        reports gives each one's status line in statuses."""
        assert isinstance(request, dict), f"request {request!r} is not a JSON object"
        with self.answering():
            op = request.get("op")
            reply = (self.settled() if op == "settled" else self.changed(request.get("since"), request.get("wait", FOLLOW_SECONDS)) if op == "changed" else
                     self.latest_reply(self.watchings, set()) if op == "latest" else self.event(request.get("event")) if op == "event" else
                     self.follow(request.get("event"), request.get("since"), request.get("wait", FOLLOW_SECONDS)) if op == "follow" else
                     self.check() if op == "check" else
                     {"error": f"unknown request {op!r}; ask for latest, settled, changed, check, event or follow"})
        # A follow request that nothing answered within its wait says only so.
        expected = 0 if op == "follow" and reply.get("unchanged") else 1
        assert sum(key in reply for key in ("reports", "output", "error")) == expected, f"the reply {reply!r} to {op!r} gives not exactly one of reports, output and an error"
        return {**reply, "version": self.version}

    @contextmanager
    def answering(self) -> Iterator[None]:
        """Counts a request as open for the block, so the daemon does not stop for want of clients while it answers,
        and counts it as the latest ask once it is answered."""
        with self.counting:
            assert self.open >= 0, f"the daemon counts {self.open} open requests before this one; count each out once"
            self.open += 1
            self.asked = time.monotonic()
        try:
            yield
        finally:
            with self.counting:
                self.open -= 1
                self.asked = time.monotonic()
                assert self.open >= 0, f"the daemon counts {self.open} open requests; count each out once"

    def is_idle(self, idle: float) -> bool:
        """Whether no request is open and none has been asked for idle seconds."""
        assert idle > 0, f"idle time {idle} must be positive; give the seconds a daemon may wait for a client"
        with self.counting:
            waiting = time.monotonic() - self.asked
            assert waiting >= 0, f"the daemon was last asked {-waiting}s in the future; read time.monotonic"
            return self.open == 0 and waiting >= idle

    def event(self, value: object) -> dict[str, object]:
        """The hook output for value, a host's hook event, answered as the engine answers it, with the reports of the
        daemon's own watchers; an error for an event that cannot be read or that comes from another project."""
        assert self.root.is_absolute(), f"the daemon keeps state in {self.root}, a relative directory"
        event = self.own_event(value)
        if isinstance(event, str):
            return {"error": event}
        output = answer_event(event, self.root, self.settled_reports, self.project)
        assert isinstance(output, dict), f"the engine answered {event.hook_event_name} with {type(output).__name__}, not hook output"
        return {"output": output}

    def own_event(self, value: object) -> Event | str:
        """The hook event value holds, from inside the daemon's project; why not, when it cannot be read or comes from
        another project."""
        assert self.project.is_absolute(), f"the daemon's project {self.project} is relative; resolve it"
        try:
            event = event_from(value)
        except ConfigurationError as error:
            return str(error)
        project = repository_of(Path(event.cwd).resolve()) if event.cwd else None
        if project != self.project:
            return f"the event is from {event.cwd or 'no directory'}, not {self.project}; send it to its own project's daemon"
        assert event.cwd, f"the event {event} from {self.project} names no directory"
        return event

    def follow(self, value: object, since: object, wait: object) -> dict[str, object]:
        """Once the watchers have published more than since reports, the hook output their settled reports give the
        session value names, a host's event, read as engine.py follow reads them, with how many they have published,
        the generation to ask after next; after wait seconds with none, at most FOLLOW_SECONDS, that nothing changed."""
        event = self.own_event(value)
        problem = event if isinstance(event, str) else waiting_problem(since, wait)
        if problem is not None:
            return {"error": problem}
        assert isinstance(event, Event) and isinstance(since, int), f"follow was given {event!r} since {since!r}"
        generation, unreadable = self.published_after(since, float(wait))
        if unreadable is not None:
            return {"error": unreadable}
        if generation <= since:
            return {"generation": since, "unchanged": True}
        try:
            reports = self.settle(restart=False)
        except ConfigurationError as error:
            return {"error": str(error)}
        output = guarded(lambda: followed_output(event, self.root, reports, self.project))
        assert isinstance(output, dict), f"following {event.session_id} gave {output!r}, not hook output"
        return {"generation": max(generation, self.generation()), "output": output}

    def published_after(self, since: int, wait: float) -> tuple[int, str | None]:
        """How many reports the watchers have published, once that is more than since or wait seconds have passed,
        and why the project's watchers can no longer be read, which ends the wait at once; None while they can."""
        assert since >= 0 and 0 < wait <= FOLLOW_SECONDS, f"published_after was asked since {since} for {wait}s"
        unreadable = None
        for _ in range(int(wait / TICK_SECONDS) + 1):
            unreadable = self.discover_quietly()
            if unreadable is not None or self.generation() > since:
                break
            time.sleep(TICK_SECONDS)
            # A client waiting here is still following, so the daemon does not stop for want of one.
            self.asked = time.monotonic()
        generation = self.generation()
        assert generation >= 0, f"the watchers have published {generation} reports"
        return generation, unreadable

    def settled_reports(self) -> list[Report]:
        """Every watcher's settled report, as settled answers a client, or ConfigurationError for why there are none."""
        reports = self.settle()
        assert all(isinstance(report, Report) for report in reports), f"settling gave {reports!r}, not reports"
        assert len(reports) <= len(self.watchings), f"{len(reports)} settled reports from {len(self.watchings)} watchers; give one each at most"
        return reports

    def latest_reply(self, watchings: list[Watching], timed_out: set[int]) -> dict[str, object]:
        """Each of watchings' latest report, leaving out those with none yet, and a timeout report for each index
        in timed_out, as a reply to a client."""
        assert timed_out <= set(range(len(watchings))), f"timed out indexes {sorted(timed_out)} are not among {len(watchings)} watchers"
        reports = self.latest_reports(watchings, timed_out)
        assert len(reports) <= len(watchings), f"{len(reports)} reports from {len(watchings)} watchers; give one each at most"
        return reports_reply(reports, len(watchings))

    def latest_reports(self, watchings: list[Watching], timed_out: set[int]) -> list[Report]:
        """Each of watchings' latest report, leaving out those with none yet, and a timeout report for each index
        in timed_out."""
        assert timed_out <= set(range(len(watchings))), f"timed out indexes {sorted(timed_out)} are not among {len(watchings)} watchers"
        latest = [timed_out_report(each.watcher, command_line(each.watcher["argv"]),
                                   TimedOut(command_line(each.watcher["argv"]), seconds_of(each.watcher, "timeout", COMMAND_TIMEOUT), ""))
                  if index in timed_out else each.latest() for index, each in enumerate(watchings)]
        reports = [report for report in latest if report is not None]
        assert len(reports) <= len(watchings), f"{len(reports)} reports from {len(watchings)} watchers; give one each at most"
        return reports

    def discover(self) -> None:
        """Searches the project for its watchers afresh and starts each with a watch command the daemon lacks, so one
        scaffolded since the daemon started is checked too, as the Claude Code plugin searches at each turn. A watcher
        no longer found keeps running, as it does there."""
        assert self.project.is_dir(), f"the daemon's project {self.project} is no longer a directory"
        with self.finding:
            known = {key_of(each.watcher["name"], each.watcher.get("dir")) for each in self.watchings}
            found = [Watching(watcher, self.project) for watcher in find_watchers(self.project)
                     if watcher.get("argv") and key_of(watcher["name"], watcher.get("dir")) not in known]
            for each in found:
                each.start()
            # A new list, so a reply reading the old one meanwhile sees each watcher once.
            self.watchings = [*self.watchings, *found]
        keys = {key_of(each.watcher["name"], each.watcher.get("dir")) for each in self.watchings}
        assert len(keys) == len(self.watchings), f"{self.project} has watchers {sorted(keys)} more than once; add each key once"

    def changed(self, since: object, wait: object) -> dict[str, object]:
        """Once the watchers have published more than since reports, their settled reply with how many they have
        published, the generation to ask after next; after wait seconds with none, at most FOLLOW_SECONDS, a reply
        that nothing changed.
        A watch command that exited is not started again here, as a hook's settled request does that."""
        assert self.watchings is not None, "changed was asked of a daemon with no watchers list; build it with Daemon(project, root)"
        problem = waiting_problem(since, wait)
        if problem is not None:
            return {"error": problem}
        assert isinstance(since, int) and isinstance(wait, (int, float)), f"changed was given since {since!r} and wait {wait!r}"
        generation, unreadable = self.published_after(since, float(wait))
        if unreadable is not None:
            return {"error": unreadable}
        if generation <= since:
            return {"reports": [], "generation": since, "unchanged": True}
        reply = self.settled(restart=False)
        reply["generation"] = max(generation, self.generation())
        assert "error" in reply or reply["generation"] > since, f"changed answered generation {reply.get('generation')} after {since} with reports; answer a later one"
        return reply

    def generation(self) -> int:
        """How many reports the project's watchers have published in all."""
        assert isinstance(self.watchings, list), f"the daemon's watchers are {self.watchings!r}; build it with Daemon(project, root)"
        total = sum(each.published() for each in self.watchings)
        assert total >= 0, f"the watchers have published {total} reports; each counts up from 0"
        return total

    def discover_quietly(self) -> str | None:
        """Searches for watchers as discover does; why it could not, instead of raising."""
        assert self.project is not None, "the daemon has no project; build it with Daemon(project, root)"
        try:
            self.discover()
        except ConfigurationError as error:
            assert str(error), f"reading {self.project}'s watchers raised {type(error).__name__} with no reason; give it one"
            return str(error)
        return None

    def settled(self, restart: bool = True) -> dict[str, object]:
        """The reply settle gives, as latest answers a client, or an error saying why the watchers gave none. restart
        starts again each watch command that has exited, as a hook asks; a follower does not."""
        watchers = len(self.watchings)
        try:
            reports = self.settle(restart)
        except ConfigurationError as error:
            return {"error": str(error)}
        reply = reports_reply(reports, len(self.watchings))
        assert len(reports) >= watchers, f"settled with {len(reports)} reports from {watchers} watchers"
        assert len(reports) <= reply["watchers"], f"settled with {len(reports)} reports from {reply['watchers']} watchers; give one each at most"
        return reply

    def check(self) -> dict[str, object]:
        """Every check's report as of now, as a hook's checks give them: each watch command's settled build, and each
        full suite with no watch command run again; an error saying why when there are none."""
        assert self.project.is_dir(), f"the daemon's project {self.project} is no longer a directory"
        try:
            watchers = find_watchers(self.project)
            reports = run_persistent_checks(self.project, watchers, self.root, self.settle)
        except ConfigurationError as error:
            return {"error": str(error)}
        reply = reports_reply(reports, len(watchers))
        assert len(reports) <= len(watchers), f"{len(reports)} reports from {len(watchers)} checks; give one each at most"
        return reply

    def settle(self, restart: bool = True) -> list[Report]:
        """Waits until each watcher has settled, inactive for its settle time since it was asked with a report, or
        outlived its timeout, then gives each one's latest report, a timeout report for each that timed out, as the
        model's TimesOut gives; ConfigurationError when the project's watchers can no longer be read or one could not
        start. restart starts again each watch command that has exited."""
        asked = time.monotonic()
        failure = self.discover_quietly()
        if failure is not None:
            raise ConfigurationError(failure)
        watchings = self.watchings
        assert all(each.thread is not None for each in watchings), f"settled was asked before serve started watchers {[each.watcher['name'] for each in watchings if each.thread is None]}"
        for each in watchings:
            if restart and not each.is_running():
                each.start()
        timed_out = self.wait_until_settled(watchings, asked)
        failures = [failure for failure in (each.cannot_start() or each.gave_no_report() for each in watchings) if failure is not None]
        if failures:
            raise ConfigurationError("; ".join(failures))
        reports = self.latest_reports(watchings, timed_out)
        assert len(reports) == len(watchings), f"settled with {len(reports)} reports from {len(watchings)} watchers"
        return reports

    def wait_until_settled(self, watchings: list[Watching], asked: float) -> set[int]:
        """The indexes in watchings of those that outlived their timeout from asked, once every other one has been
        inactive for its settle time since asked, with no output and no change in its processes, and has a report."""
        assert asked <= time.monotonic(), f"settling was asked at {asked}, after now; pass when the client asked"
        seen = [each.activity() for each in watchings]
        inactive_since = [asked] * len(watchings)
        # Every watcher has settled or timed out by its timeout, so the longest bounds the wait.
        longest = max((seconds_of(each.watcher, "timeout", COMMAND_TIMEOUT) for each in watchings), default=0.0)
        settles = [seconds_of(each.watcher, "settle", SETTLE_SECONDS) for each in watchings]
        # Looking a few times within the shortest settle time keeps a short one from waiting a whole tick more.
        sample = min([TICK_SECONDS, *(settle / 4 for settle in settles)])
        settled: set[int] = set()
        timed_out: set[int] = set()
        count = len(watchings)
        for _ in range(int((longest + max(settles, default=0.0)) / sample) + 2):
            time.sleep(sample)
            # A client waiting here is still asking, so the daemon does not stop for want of one.
            self.asked = now = time.monotonic()
            settled, timed_out = set(), set()
            for index, each in enumerate(watchings):
                activity = each.activity()
                if activity != seen[index]:
                    seen[index], inactive_since[index] = activity, now
                if now - inactive_since[index] >= settles[index] and each.latest() is not None or each.cannot_start() is not None or each.gave_no_report() is not None:
                    settled.add(index)
                elif now - asked >= seconds_of(each.watcher, "timeout", COMMAND_TIMEOUT):
                    timed_out.add(index)
            if len(settled) + len(timed_out) == count:
                break
        assert len(settled) + len(timed_out) == len(watchings), f"stopped waiting with {len(watchings) - len(settled) - len(timed_out)} watchers neither settled nor timed out"
        return timed_out

def serve(project: Path, root: Path, idle: float) -> None:
    """Runs project's watchers and answers clients until none has asked for idle seconds; returns at once when another
    daemon already serves project."""
    assert idle > 0, f"idle time {idle} must be positive; give the seconds a daemon may wait for a client"
    path = Path(socket_path(project, root))
    lock = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    if not try_exclusive(lock):
        os.close(lock)
        return
    # The lock file names the daemon holding it, so whoever needs to can find it.
    os.ftruncate(lock, 0)
    os.write(lock, f"{os.getpid()}\n".encode())
    path.unlink(missing_ok=True)
    daemon = Daemon(project, root)
    # A project whose watchers cannot be read is served all the same: each request reads them afresh, and says why
    # they cannot be read when they still cannot.
    unreadable = daemon.discover_quietly()
    assert unreadable is not None or all(each.thread is not None for each in daemon.watchings), f"{project}'s watchers were found but not started"
    server = Server(path, daemon.answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while not daemon.is_idle(idle):
            time.sleep(TICK_SECONDS)
    finally:
        server.shutdown()
        server.server_close()
        for each in daemon.watchings:
            each.stop()
        path.unlink(missing_ok=True)
        os.close(lock)
    assert not path.exists(), f"{path} outlived its daemon; unlink it on the way out"


def latest(project: Path, root: Path, op: str = "latest") -> list[Report]:
    """Every watcher's latest report in project, from its daemon; a watcher with no complete build yet has none.
    With op "settled", the daemon answers once its watchers have settled, so each report covers the files as they
    were when it was asked."""
    assert project.is_absolute(), f"project {project} is relative; resolve it"
    assert op in ("latest", "settled"), f"latest was asked for {op!r}; ask for latest or settled"
    return reports_of(ask(project, root, {"op": op}), project)


def reports_of(reply: dict[str, object], project: Path) -> list[Report]:
    """The reports in reply, the daemon's for project, or ConfigurationError with why it gave none."""
    assert isinstance(reply, dict), f"the daemon for {project} replied {reply!r}, not an object"
    if "error" in reply:
        raise ConfigurationError(f"the overwatch daemon for {project} refused: {reply['error']}")
    reports = [report_from(value) for value in reply.get("reports", [])]
    assert all(isinstance(report, Report) for report in reports), f"the daemon for {project} sent reports {reply.get('reports')!r}"
    return reports


def next_reports(project: Path, root: Path, since: int, wait: float) -> tuple[int, list[Report] | None]:
    """The generation to ask after next, and every watcher's settled report once the project's watchers have
    published more than since reports; None for the reports when none published within wait seconds."""
    assert project.is_absolute() and since >= 0, f"next_reports was asked about {project} since {since}; pass an absolute project and a generation"
    reply = ask(project, root, {"op": "changed", "since": since, "wait": wait})
    if "error" in reply:
        raise ConfigurationError(f"the overwatch daemon for {project} refused: {reply['error']}")
    generation = reply.get("generation")
    if not isinstance(generation, int) or generation < since:
        raise ConfigurationError(f"the overwatch daemon for {project} answered generation {generation!r} after {since}; restart it")
    reports = None if reply.get("unchanged") else [report_from(value) for value in reply.get("reports", [])]
    assert reports is not None or generation == since, f"the daemon for {project} said nothing changed but moved from generation {since} to {generation}"
    return generation, reports


def project_link(cwd: Path, root: Path) -> dict[str, str]:
    """The git repository holding cwd and the socket its daemon answers on, once one is running there, started when
    none was; nothing outside a repository, which overwatch does not check."""
    assert cwd.is_absolute() and root.is_absolute(), f"project_link was given {cwd} and data directory {root}; resolve both"
    project = repository_of(cwd)
    if project is None:
        return {}
    # An outdated daemon answers once and is stopped, so asking again starts this engine's before a host links to it.
    reply = ask(project, root, {"op": "latest"})
    if is_outdated(reply):
        reply = ask(project, root, {"op": "latest"})
    if is_outdated(reply):
        raise ConfigurationError(f"an overwatch daemon of release {reply.get('version')} came back for {project} after it was stopped; "
                                 f"end the sessions of that older release, which keep starting it")
    link = {"project": str(project), "socket": socket_path(project, root)}
    assert link["socket"].startswith(str(root)) and ("reports" in reply or "error" in reply), f"the daemon for {project} answered {reply!r} to latest"
    return link


def main() -> None:
    """`daemon.py serve PROJECT --data DIR` runs a daemon; `daemon.py latest PROJECT --data DIR` prints its reports;
    `daemon.py connect DIR --data DIR` prints the project holding a directory and the socket of its running daemon."""
    parser = argparse.ArgumentParser(description="Run or ask a project's overwatch daemon.")
    parser.add_argument("action", choices=("serve", "latest", "connect"))
    parser.add_argument("project", type=Path)
    parser.add_argument("--data", default=None, help="the data directory; PLUGIN_DATA or ~/.cache/overwatch when left out")
    parser.add_argument("--idle", type=float, default=IDLE_SECONDS, help="seconds with no client before the daemon stops")
    args = parser.parse_args()
    assert args.action in ("serve", "latest", "connect"), f"argparse let through action {args.action!r}"
    if args.action == "connect":
        # Every problem is printed as the daemon replies with one, so the host that asked can tell the user.
        try:
            print(json.dumps(project_link(args.project.resolve(), Path(data_root(args.data or os.environ.get("PLUGIN_DATA"))))))
        except ConfigurationError as error:
            print(json.dumps({"error": str(error)}))
        return
    root = Path(data_root(args.data or os.environ.get("PLUGIN_DATA")))
    project = args.project.resolve()
    if args.action == "serve":
        # Killing the daemon ends it as running out of clients does, stopping its watchers on the way out.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        serve(project, root, args.idle)
    else:
        print(json.dumps([asdict(report) for report in latest(project, root)]))
    assert project.is_absolute(), f"project {project} is relative; resolve it"


if __name__ == "__main__":
    main()
