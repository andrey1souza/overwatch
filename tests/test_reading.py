"""How a check's output is read as a run: a summary line it prints for people, or a JSON record of each run.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import unittest

from codex_hook import CodexHook, write
import discovery
import reading
import running

# What `zanity check . --plain` prints for two findings: one record per finding, then the summary.
ZANITY_FAILING = "".join(
    f'path="calc.py"\tline={line}\tcolumn=5\tseverity="warning"\trule="{rule}"\tmessage="{message}"\tfix="Handle it."\t'
    f'matching_total=null\tnext_offset=null\tedit_start=null\tedit_end=null\tedit_text=null\tid="{id}"\tclassification="unclassified"\n'
    for line, rule, message, id in (
        (1, "dead-symbol", "'f' is a function that nothing refers to.", "ba4ccb9f687bffd53f6f5176d8eb3ee6263cd74a332002b2b20408e3325566d4"),
        (4, "swallowed-error", "This error handler does nothing.", "cdde7f46bc45c60ec4c5cab46a974f59403f54448133a3abefc633b26ce88853"),
    )
) + "zanity: 0 errors and 2 warnings in 1 of 1 file\n"

# A watcher whose command prints one JSON object per run, as `zanity check . --watch --json` does.
JSON_WATCHER: discovery.Watcher = {"name": "lint", "marker": "lint", "argv": ["lint", "--watch", "--json"], "format": "json"}
SWALLOWED = {"path": "calc.py", "line": 4, "column": 5, "severity": "warning", "rule": "swallowed-error", "message": "This error handler does nothing.",
             "id": "cdde7f46bc45c60ec4c5cab46a974f59403f54448133a3abefc633b26ce88853"}


def json_run(findings: list[dict[str, object]], files: int = 1) -> str:
    """One run as a JSON watcher prints it: its findings and their totals, compact on one line."""
    errors = sum(1 for finding in findings if finding["severity"] == "error")
    totals = {"errors": errors, "warnings": len(findings) - errors, "files": files, "flagged": len({finding["path"] for finding in findings}),
              "skipped": 0, "elapsed_ms": 3}
    return json.dumps({"findings": findings, "totals": totals}, separators=(",", ":"))


class ReadingTests(CodexHook):
    def test_colour_codes_are_read_through(self) -> None:
        output = "\x1b[0m\x1b[31mFAILED\x1b[0m | 1 passed | 1 failed\n\x1b[0m\x1b[38;5;12mWatcher\x1b[0m Test failed. Restarting..."
        report = reading.read_report(next(w for w in discovery.WATCHERS if w["name"] == "deno"), output)
        assert report is not None, f"deno's summary was not found in {output!r}; check its summary pattern"
        self.assertTrue(report.failed)
        self.assertEqual(report.summary, "FAILED | 1 passed | 1 failed")

    def test_zanity_names_each_finding_by_path_rule_and_id(self) -> None:
        zanity = next(checker for checker in discovery.CHECKERS if checker["name"] == "zanity")
        self.assertIn("--plain", zanity["argv"])
        report = reading.read_report(zanity, ZANITY_FAILING)
        assert report is not None, f"zanity's summary was not found in {ZANITY_FAILING!r}; check its summary pattern"
        self.assertEqual(report.failures, ("calc.py dead-symbol ba4ccb9f687b", "calc.py swallowed-error cdde7f46bc45"))

    def test_a_zanity_summary_ending_in_how_long_the_check_took_is_read_as_the_run_it_ends(self) -> None:
        zanity = next(checker for checker in discovery.CHECKERS if checker["name"] == "zanity")
        for took in ("42ms", "0.51s", "1m05s"):
            with self.subTest(took=took):
                clean = reading.read_report(zanity, f"zanity: checked 235 files, skipped 1120 files, no issues found ({took}).\n")
                failing = reading.read_report(zanity, f"zanity: 2 errors, 0 warnings in 1/235 files, skipped 1120 files ({took}).\n")
                assert clean is not None and failing is not None, f"a zanity summary timed {took} was not read; check its summary pattern"
                self.assertEqual((clean.failed, failing.failed), (False, True))

    def test_a_json_run_is_read_from_its_totals_and_findings(self) -> None:
        failing = reading.read_report(JSON_WATCHER, f"lint: a notice on stderr\n{json_run([SWALLOWED])}\n")
        clean = reading.read_report(JSON_WATCHER, f"{json_run([], files=2)}\n")
        assert failing is not None and clean is not None, "a JSON run with totals was not read; read the line holding findings and totals"
        self.assertEqual((failing.failed, failing.failures, failing.summary), (True, ("calc.py swallowed-error cdde7f46bc45",), "0 errors, 1 warning in 1/1 file"))
        self.assertEqual((clean.failed, clean.failures, clean.summary), (False, (), "checked 2 files, no issues found"))

    def test_a_json_watch_stream_is_read_as_its_latest_complete_run(self) -> None:
        partial = '{"findings":['
        output = f"{json_run([SWALLOWED])}\n{json_run([])}\n{partial}"
        report = reading.read_report(JSON_WATCHER, output)
        assert report is not None, f"no run was read from {output!r}; read its last complete run"
        self.assertFalse(report.failed)
        self.assertEqual(reading.last_build(JSON_WATCHER, output)[1], f"\n{partial}")

    def test_a_json_watcher_reads_output_without_a_run_record_as_no_run(self) -> None:
        for output in ("[]\n", '{"findings":[]}\n', "lint: checked 1 file, no issues found.\n"):
            with self.subTest(output=output):
                self.assertIsNone(reading.read_report(JSON_WATCHER, output))
        exited = reading.read_report(JSON_WATCHER, "[]\n", 2)
        assert exited is not None, "a JSON watcher that exited nonzero with no run gave no report; read it by its exit code"
        self.assertEqual((exited.failed, exited.summary), (True, "exited with code 2"))

    def test_a_json_watcher_that_gave_no_run_says_what_a_run_record_holds(self) -> None:
        message = running.unmatched(JSON_WATCHER, ["lint", "--watch", "--json"], "[]")
        self.assertIn("lint --watch --json printed no JSON run record holding findings and totals", message)
        self.assertNotIn("summary pattern", message)

    def test_a_json_watch_command_run_once_stops_after_its_first_run(self) -> None:
        script = self.bin / "lint"
        write(script, f"#!/bin/sh\necho '{json_run([SWALLOWED])}'\nexec sleep 30\n")
        script.chmod(0o755)
        [report] = running.run_checks(self.cwd, [{**JSON_WATCHER, "argv": [str(script), "--watch", "--json"], "timeout": 10}])
        self.assertEqual((report.failed, report.failures), (True, ("calc.py swallowed-error cdde7f46bc45",)))


if __name__ == "__main__":
    unittest.main()
