"""The state spec/Overwatch.tla gives overwatch, as the engine keeps it: each part of the system the engine owns and
each record those parts hold, with the model's names and the types TypeOK gives them. tests/test_spec_types.py holds
the two to each other, so the engine's state compares with the model's by equality.

A version is the fingerprint of the workspace a check ran on, where the model numbers its versions; a name is one
failure a check reports, or "timeout" when the check outlived its deadline.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NewType

Version = NewType("Version", str)
Name = NewType("Name", str)


@dataclass(frozen=True)
class Snapshot:
    """A completed build waiting to be read: the watcher's count of builds when it completed, the version it built,
    and its failures."""
    id: int
    at: Version
    failures: frozenset[Name]


@dataclass(frozen=True)
class Report:
    """The latest build read: whether one has been, which build it was, the version it built, and its failures."""
    known: bool
    id: int
    at: Version
    failures: frozenset[Name]


@dataclass(frozen=True)
class Baseline:
    """The failures a check already had when the session started, which only failures outside it are new against."""
    known: bool
    at: Version
    failures: frozenset[Name]


@dataclass(frozen=True)
class Message:
    """A message for the agent: whether one is held, whether it may wake an idle agent, and the failures it tells."""
    held: bool
    waking: bool
    failures: frozenset[Name]


@dataclass(frozen=True)
class Signature:
    """What the agent was last told: nothing, the new failures of a regression, or that the checks pass again."""
    kind: Literal["none", "failed", "recovered"]
    fresh: frozenset[Name]


@dataclass(frozen=True)
class WatcherState:
    """One check's watcher: whether a build runs, the version it started from, whether a change waits for the next
    build, whether the watcher has built once, how many builds it has completed, those not read yet, and how long the
    running build has taken, and whether the running build shows work, which only a build that does has a clock."""
    busy: bool
    start: Version
    quiet: bool
    installed: bool
    produced: int
    pending: tuple[Snapshot, ...]
    elapsed: int
    shows: bool


@dataclass(frozen=True)
class SessionState:
    """What one session knows of one check: the last build it read, the latest report, its baseline, whether the
    last report regressed, what the agent was last told, whether the next read follows the session's own edit, and
    whether the session has edited since the commit its baseline belongs to."""
    consumed: int
    report: Report
    baseline: Baseline
    was_failing: bool
    told: Signature
    edited: bool
    touched: bool
