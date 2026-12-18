"""TCR, test && commit || revert: after the agent's edit, commit the workspace when no check newly fails, and discard
the edit when one does. A revert saves nothing, so only a clean workspace at the session's start makes it safe.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

from collections.abc import Collection
from contextlib import suppress
from typing import Any
from dataclasses import dataclass, replace
from pathlib import Path
import subprocess

from discovery import read_override
from messages import GIT_FAILED, REVERTED, REVERTED_PARTLY, SLOW, context_output, is_regression, tcr_off
from records import TIMED_OUT, Event, Read, State
from workspace import fingerprint


# How long a git command may take, in seconds: a commit runs the project's own git hooks.
GIT_TIMEOUT = 60

# How many changed paths a commit subject or a refusal names.
SUBJECT_PATHS = 3

# The checks that watch something other than the files the agent edits: a new commit upstream is no fault of the edit.
OUTSIDE_CHECKS = frozenset({"git"})

# What makes a change red besides a failing check, as the notice says it.
CONFLICT = "a path is in conflict"
CHANGED = "files changed while the checks ran"
CONFIG = "the project's .overwatch.json changed"
CONFIG_FILE = ".overwatch.json"

# How the names of checks are joined in a notice.
NAMES = ", "

# The identities git asks for when it commits, and why TCR stays off when it lacks one: every green edit would fail to commit.
IDENTITIES = ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")
NO_IDENTITY = "git has no name and email to commit with, so no green edit could be committed; set user.name and user.email"

# The status letters after which a porcelain entry is followed by the path the file came from: a rename and a copy.
ORIGIN_FOLLOWS = "RC"

# The width of the two status letters and the space before a path in a porcelain status line.
STATUS_WIDTH = 3


class TcrError(Exception):
    """A git command TCR ran failed; the message says which and why."""


@dataclass(frozen=True)
class Verdict:
    """What TCR did for one event: the state to save, whether it discarded the edit, and what to tell the agent."""
    state: State
    reverted: bool = False
    text: str | None = None


def git(cwd: Path, args: list[str]) -> str:
    """The output of git run in the repository at cwd, or TcrError with git's own words when it fails."""
    assert cwd.is_absolute() and args, f"git was given {cwd} and {args}; pass the repository's absolute path and a subcommand"
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=GIT_TIMEOUT, check=True)
    except subprocess.CalledProcessError as error:
        raise TcrError(f"git {args[0]} failed: {error.stderr.strip() or error.stdout.strip()}") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise TcrError(f"git {args[0]} could not run: {error}") from error
    assert isinstance(result.stdout, str), f"git {args[0]} gave {type(result.stdout).__name__}; read its output as text"
    return result.stdout


def status(cwd: Path) -> list[str]:
    """The porcelain status line of each path that differs from the commit checked out, ignored files left out."""
    entries = iter([entry for entry in git(cwd, ["status", "--porcelain", "-z", "--untracked-files=all"]).split("\0") if entry])
    lines = []
    for entry in entries:
        lines.append(entry)
        if entry[0] in ORIGIN_FOLLOWS or entry[1] in ORIGIN_FOLLOWS:
            next(entries, None)
    assert all(len(line) > STATUS_WIDTH for line in lines), f"status of {cwd} gave {lines}; each line is two letters, a space and a path"
    assert len(set(lines)) == len(lines), f"status of {cwd} listed a path twice: {lines}"
    return lines


def is_conflicted(lines: list[str]) -> bool:
    """Whether a merge or rebase has left a path in conflict, which no edit has finished resolving."""
    assert all(len(line) > STATUS_WIDTH for line in lines), f"{lines} are not status lines; pass what status gave"
    conflicted = any("U" in line[:2] or line[:2] in ("AA", "DD") for line in lines)
    assert not conflicted or lines, "a conflict was found in no status line"
    return conflicted


def missing_identities(cwd: Path) -> list[str]:
    """The identities, author and committer, that git cannot give a name and email for in cwd."""
    assert cwd.is_absolute(), f"missing_identities was given {cwd}; pass the repository's absolute path"
    missing = []
    for identity in IDENTITIES:
        try:
            git(cwd, ["var", identity])
        except TcrError:
            missing.append(identity)
    assert set(missing) <= set(IDENTITIES), f"{missing} names an identity that was not asked for"
    return missing


def refusal(cwd: Path) -> str | None:
    """Why TCR cannot start in cwd, or None: it needs no change that a revert would discard, and a git identity to
    commit with."""
    assert cwd.is_absolute(), f"refusal was given {cwd}; pass the repository's absolute path"
    try:
        dirty = [line[STATUS_WIDTH:] for line in status(cwd)]
    except TcrError as error:
        return str(error)
    assert all(dirty), f"the status of {cwd} named an empty path"
    if dirty:
        return f"the workspace has uncommitted changes ({', '.join(dirty[:SUBJECT_PATHS])}), which a revert would discard"
    return NO_IDENTITY if missing_identities(cwd) else None


def commit(cwd: Path, paths: list[str]) -> None:
    """Commits every change in the workspace, named by the first of paths."""
    assert paths, "a commit was asked for with no changed path; commit only a workspace that differs from the commit"
    git(cwd, ["add", "-A"])
    git(cwd, ["commit", "-q", "-m", f"tcr: {', '.join(paths[:SUBJECT_PATHS])}"])
    assert len(set(paths)) == len(paths), f"commit was given {paths}; pass each path once"


def revert(cwd: Path) -> list[str]:
    """Discards every change since the commit checked out: edits to its files, then the files created since. Gives the
    paths git left in the workspace, such as a nested repository. TcrError when the reset fails."""
    assert cwd.is_absolute(), f"revert was given {cwd}; pass the repository's absolute path"
    git(cwd, ["reset", "--hard", "-q"])
    with suppress(TcrError):
        git(cwd, ["clean", "-fdq"])
    assert cwd.is_dir(), f"{cwd} is gone after the discard"
    return [line[STATUS_WIDTH:] for line in status(cwd)]


def started(current: State, cwd: Path) -> Verdict:
    """TCR's start, decided once at a session's first SessionStart: on in a clean workspace that the checks leave as
    it is, off, with the reason, in any other."""
    assert cwd.is_absolute(), f"started was given {cwd}; pass the repository's absolute path"
    assert current.tcr is None, "a session that has decided keeps its decision"
    why = refusal(cwd)
    if why is None and any(TIMED_OUT in report.failures for report in current.reports):
        why = "a check timed out on the clean workspace; raise its `timeout` or make it faster"
    if why is None and fingerprint(cwd) != current.fingerprint:
        why = "a check changes files in the workspace, so no edit could be judged"
    assert why is None or why, "a refusal must give its reason"
    return Verdict(replace(current, tcr=why is None), text=tcr_off(why) if why else None)


def discarded(current: State, reasons: list[str], timed_out: list[str], remaining: list[str]) -> Verdict:
    """The verdict after a discard: the state to save, and the notice naming why the change was red and the paths that
    stayed."""
    assert reasons or timed_out, "a discard has a reason"
    assert all(reasons + timed_out), f"reasons {reasons + timed_out} must each be named"
    parts = [REVERTED_PARTLY.format(NAMES.join(remaining[:SUBJECT_PATHS])) if remaining else REVERTED, f"Red: {NAMES.join(reasons)}." if reasons else "", SLOW.format(NAMES.join(timed_out)) if timed_out else ""]
    fresh = replace(current, failed=False, told=None, signatures=(), fingerprint=None)
    return Verdict(fresh, True, " ".join(part for part in parts if part))


def acted(current: State, cwd: Path) -> Verdict:
    """What TCR does to a workspace edited by the agent: commits it when it is green, discards it when it is red.
    Red is a new failure, a timeout, a path in conflict, a file that changed while the checks ran, a change to the
    project's config, or a commit that fails. A git failure never turns TCR off: it is told, and the workspace is
    judged again at the next event. After a discard nothing is known of the workspace, so the next event checks it afresh."""
    assert current.tcr, "TCR acts only in a session it started in"
    assert cwd.is_absolute(), f"acted was given {cwd}; pass the repository's absolute path"
    try:
        lines = status(cwd)
        if not lines:
            return Verdict(current)
        paths = [line[STATUS_WIDTH:] for line in lines]
        reasons = [report.name for report in current.reports if report.name not in OUTSIDE_CHECKS and is_regression(report, current.baseline)]
        reasons += [text for text, is_red in ((CONFLICT, is_conflicted(lines)), (CHANGED, fingerprint(cwd) != current.fingerprint), (CONFIG, CONFIG_FILE in paths)) if is_red]
        if not reasons:
            try:
                commit(cwd, paths)
                return Verdict(current)
            except TcrError as error:
                reasons.append(f"the commit failed: {error}")
        remaining = revert(cwd)
    except TcrError as error:
        return Verdict(current, text=GIT_FAILED.format(error))
    return discarded(current, reasons, [report.name for report in current.reports if TIMED_OUT in report.failures], remaining)


def judged(event: Event, editing: Collection[str], cwd: Path, read: Read) -> Verdict:
    """TCR's verdict on read: its start at a session's first SessionStart in a project with "mode": "tcr", its action
    after a tool in editing once started, else nothing. The config is read only at the start, so the agent cannot
    turn TCR off by editing it."""
    assert cwd.is_absolute() and event.hook_event_name, f"judged was given {cwd} and {event}; pass the repository and the event"
    assert event.tool_name not in editing or event.tool_name, "an event without a tool is no editing tool's"
    if event.hook_event_name == "SessionStart" and read.current.tcr is None and read_override(cwd).get("mode") == "tcr":
        return started(read.current, cwd)
    if read.current.tcr and event.hook_event_name == "PostToolUse" and event.tool_name in editing:
        return acted(read.current, cwd)
    return Verdict(read.current)


def unheard(read: Read, verdict: Verdict) -> Read:
    """read, as the engine tells the agent of it: after a discard, as though the agent had not been told of the failure,
    so it hears which failure its discarded change had, whether or not it heard of it before."""
    assert read.old is not None and read.current is not None, "a read holds the state before and after"
    assert not verdict.reverted or not verdict.state.failed, "a discard leaves no failure standing in the state it saves"
    return replace(read, old=replace(read.old, told=None)) if verdict.reverted else read


def with_verdict(output: dict[str, Any], event_name: str, verdict: Verdict) -> dict[str, Any]:
    """output with what TCR says added to the agent's context after the engine's own text, and the host told the edit
    was discarded, so it keeps the notice past a later green result."""
    assert isinstance(output, dict), f"told was given {type(output).__name__}; pass the hook output"
    if verdict.text:
        context = output.get("hookSpecificOutput", {}).get("additionalContext")
        output = {**output, **context_output(event_name, f"{context}\n\n{verdict.text}" if context else verdict.text)}
    if verdict.reverted and "overwatch" in output:
        output = {**output, "overwatch": {**output["overwatch"], "reverted": True}}
    assert not verdict.text or verdict.text in output["hookSpecificOutput"]["additionalContext"], "TCR's text was not added"
    return output
