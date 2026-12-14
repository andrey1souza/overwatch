"""How a check's output is read: the last complete build it printed, its summary, the failures it names, and the
line saying its environment, not its code, stopped it.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import re
from typing import Any

from records import Report
from discovery import FORMATS, TABLE, Watcher, language_of


# Colour codes, which some tools (deno) print even into a pipe.
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# A line that may hold a JSON watcher's run record: one object, alone on its line.
RECORD_LINE = re.compile(r"^\{.*\}[ \t\r]*$", re.MULTILINE)


# Lines that mean a command could not run where it is, which no change to the code fixes.
ENVIRONMENT: tuple[re.Pattern[str], ...] = tuple(re.compile(pattern) for pattern in TABLE["environment"])


def command_for(watcher: Watcher) -> tuple[list[str], bool] | None:
    """The command to run for a watcher's first result, and whether to stop it after its report."""
    baseline, argv = watcher.get("baseline"), watcher.get("argv")
    selected = (list(baseline), False) if baseline else (list(argv), True) if argv else None
    assert selected is None or selected[0], f"{watcher['name']} selected an empty command; return None when it has none"
    assert selected is None or selected[1] == (not baseline), f"{watcher['name']} would stop its baseline after a report; only stop argv"
    return selected


def command_line(argv: list[str]) -> str:
    """argv as one line, for messages and logs."""
    assert argv, "command_line was given an empty command; pass the argv a watcher runs"
    line = " ".join(argv)
    assert line.startswith(argv[0]), f"command line {line} does not start with {argv[0]}; join argv in order"
    return line


def failures_in(watcher: Watcher, output: str) -> list[str]:
    """Each failing test or error the output names, once each, in order. A name is every group of its match that
    matched, trimmed and joined by a space, so a pattern can name a failure from fields apart on its line."""
    if "failure" not in watcher:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(watcher["failure"], output, re.MULTILINE):
        name = " ".join(group.strip() for group in match.groups() if group and group.strip())
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    assert len(names) == len(seen), f"failures {names} repeat a name; add each once"
    assert all(name == name.strip() and name for name in names), f"failures {names} keep blank or padded names; strip them and skip empty ones"
    return names


def environment_in(output: str) -> str | None:
    """The first line saying the command failed for want of something in its environment, not because of the code."""
    line = next((line.strip() for line in output.splitlines() if any(pattern.search(line) for pattern in ENVIRONMENT)), None)
    assert line is None or "\n" not in line, f"environment line {line} spans lines; take one line of the output"
    assert line is None or line in output, f"environment line {line} is not in the output; return the line as printed"
    return line


def reads_runs(watcher: Watcher) -> bool:
    """Whether the watcher's output marks where each run ends, by a summary line or a JSON run record, so a watch
    command can be read run by run; a watcher that marks neither is read only by its exit code."""
    marks = "summary" in watcher or watcher.get("format") == "json"
    assert watcher["name"], "reads_runs was given an unnamed watcher; table_of refuses one"
    assert watcher.get("format") in (None, *FORMATS), f"{watcher['name']} has the format {watcher.get('format')!r}, which table_of refuses"
    return marks


def run_record(line: str) -> dict[str, Any] | None:
    """The run a JSON watcher printed on line: an object of its findings, each naming its path, rule and id, and its
    totals, counting its errors, warnings, files and flagged files; None for any other line."""
    assert line.startswith("{") and line.endswith("}"), f"run_record was given {line!r}; give it a line RECORD_LINE matched, stripped"
    assert "\n" not in line, f"run_record was given {line!r}, which spans lines; give it one line"
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("findings"), list) or not isinstance(record.get("totals"), dict):
        return None
    totals, findings = record["totals"], record["findings"]
    is_counted = all(isinstance(totals.get(field), int) and totals[field] >= 0 for field in ("errors", "warnings", "files", "flagged"))
    is_named = all(isinstance(finding, dict) and all(isinstance(finding.get(field), str) for field in ("path", "rule", "id")) for finding in findings)
    return record if is_counted and is_named else None


def run_ends(watcher: Watcher, clean: str) -> list[int]:
    """Where each complete run in clean, output with its colour codes taken out, ends: after its summary line, or
    after the line holding a JSON watcher's run record."""
    assert reads_runs(watcher), f"{watcher['name']} marks no run's end; read it by its exit code instead"
    if watcher.get("format") == "json":
        ends = [line.end() for line in RECORD_LINE.finditer(clean) if run_record(line.group(0).rstrip()) is not None]
    else:
        ends = [match.end() for match in re.finditer(watcher["summary"], clean, re.MULTILINE)]
    assert ends == sorted(ends) and all(0 <= end <= len(clean) for end in ends), f"{watcher['name']}'s runs end at {ends}, outside {len(clean)} characters"
    return ends


def last_build(watcher: Watcher, output: str) -> tuple[str, str, str]:
    """The latest complete result, unread suffix, and log text including trailing checker diagnostics."""
    clean = ANSI.sub("", output)
    ends = run_ends(watcher, clean) if reads_runs(watcher) else []
    start = ends[-2] if len(ends) > 1 else 0
    end = ends[-1] if ends else len(clean)
    assert 0 <= start <= end <= len(clean), f"{watcher['name']} result spans {start}..{end} outside {len(clean)} characters"
    complete = clean[start:end]
    assert not ends or run_ends(watcher, complete), f"{watcher['name']} lost its completed run in {complete!r}"
    return complete, clean[end:], clean[start:]


def counted(count: int, noun: str) -> str:
    """count of noun, as a summary says it: 1 file, 2 files."""
    assert count >= 0, f"counted was given {count} {noun}; a run counts none or more"
    assert noun and not noun.endswith("s"), f"counted was given the noun {noun!r}; give it in the singular"
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def json_verdict(watcher: Watcher, clean: str) -> tuple[str, bool, list[str]] | None:
    """The summary, verdict and failures of the run a JSON watcher printed last in clean; None when it printed none.
    The run fails when its totals count an error or warning, whatever page of its findings it lists."""
    assert watcher.get("format") == "json", f"{watcher['name']} is read by its summary pattern, not as JSON runs"
    lines = [line.group(0).rstrip() for line in RECORD_LINE.finditer(clean)]
    records = [record for record in map(run_record, lines) if record is not None]
    if not records:
        return None
    totals, findings = records[-1]["totals"], records[-1]["findings"]
    failed = totals["errors"] + totals["warnings"] > 0
    files = counted(totals["files"], "file")
    summary = (f"{counted(totals['errors'], 'error')}, {counted(totals['warnings'], 'warning')} in {totals['flagged']}/{files}" if failed
               else f"checked {files}, no issues found")
    failures = list(dict.fromkeys(f"{finding['path']} {finding['rule']} {finding['id'][:12]}" for finding in findings))
    assert len(failures) <= len(findings), f"{watcher['name']} named {len(failures)} failures from {len(findings)} findings"
    return summary, failed, failures


def pattern_verdict(watcher: Watcher, clean: str) -> tuple[str, bool, list[str]] | None:
    """The summary, verdict and failures of the build clean ends with, read by the watcher's patterns; None when it
    has no summary line."""
    assert watcher.get("format") != "json", f"{watcher['name']} prints JSON runs; read it with json_verdict"
    match = re.search(watcher["summary"], clean, re.MULTILINE) if "summary" in watcher else None
    if match is None:
        return None
    line = match.group(0).strip()
    shown = re.search(watcher["result"], clean, re.MULTILINE) if "result" in watcher else None
    summary = shown.group(0).strip() if shown else line
    failed = "failed" in watcher and re.search(watcher["failed"], line) is not None
    assert "failed" in watcher or not failed, f"{watcher['name']} failed with no failed pattern to say so"
    return summary, failed, failures_in(watcher, clean)


def read_report(watcher: Watcher, output: str, code: int | None = None) -> Report | None:
    """Reads one build's output; a run with no summary line or run record is read by its exit code. The watcher's
    patterns are strings that table_of or apply_override checked compile, and its name a non-empty string."""
    clean, _, text = last_build(watcher, output)
    verdict = json_verdict(watcher, clean) if watcher.get("format") == "json" else pattern_verdict(watcher, clean)
    if verdict is not None:
        summary, failed, failures = verdict
    elif code is None or (code == 0 and reads_runs(watcher)):
        return None
    else:
        failures = failures_in(watcher, clean)
        failed = code != 0
        summary = (f"{len(failures)} failed" if failures else f"exited with code {code}") if failed else "passed"
    selected = command_for(watcher)
    assert selected is not None, f"{watcher['name']} reported without a command; give it argv or baseline in watchers.json"
    report = Report(
        name=watcher["name"],
        language=language_of(watcher),
        command=command_line(selected[0]),
        dir=watcher.get("dir"),
        summary=summary,
        failed=failed,
        failures=tuple(failures) if failed else (),
        environment=environment_in(clean) if failed else None,
        text=text.strip(),
    )
    assert report.failed or not report.failures, f"{watcher['name']} passed with failures {failures}; list failures only when it failed"
    return report
