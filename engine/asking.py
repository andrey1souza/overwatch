"""What Python code outside the daemon asks a project's daemon for: every watcher's report, as it stands or once
settled, and the reports after a generation, as a follower waits for them.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

from pathlib import Path

from client import ask
from discovery import ConfigurationError
from records import Report, report_from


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
