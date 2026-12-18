"""Tests of TCR: the engine commits an edit that keeps the checks green and discards one that newly fails them.
Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import unittest.mock

from codex_hook import CodexHook, read, write
import paths
from records import TIMED_OUT, First, Read, Report, State
import tcr
from workspace import fingerprint

assert paths.ROOT.is_dir(), f"{paths.ROOT} is not the repository; import paths to put engine/ on the import path"


def run_git(cwd: Path, args: list[str], check: bool = True) -> str:
    """The output of git run in cwd with args, which must succeed when check."""
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check).stdout


def put(path: Path, text: str) -> None:
    """Writes text to the file at path, replacing what it held."""
    path.write_text(text)


def put_in_new_directory(directory: Path, name: str, text: str) -> None:
    """Creates the directory and writes text to the file name in it."""
    directory.mkdir()
    (directory / name).write_text(text)


def remove_file(path: Path) -> None:
    """Deletes the file at path."""
    path.unlink()


def green_report(name: str = "python") -> Report:
    """The report of a check that passes."""
    return Report(name=name, language=name, command="check", dir=None, summary="1 passed", failed=False, failures=(), environment=None, text="")


def red_report(name: str = "python", failures: tuple[str, ...] = ("test_a",)) -> Report:
    """The report of a check that fails with failures."""
    return replace(green_report(name), summary=f"{len(failures)} failed", failed=True, failures=failures)


class TcrHookTests(CodexHook):
    def start(self) -> Path:
        """Commits the fixture project with "mode": "tcr" and a check that reads result.txt in the directory it runs in,
        and returns the project's directory."""
        result, _ = self.configure()
        write(result, "RESULT: PASS")
        config = self.cwd / ".overwatch.json"
        write(config, json.dumps({**json.loads(read(config)), "mode": "tcr"}), read(config))
        runner = self.cwd / "check.py"
        old = read(runner)
        write(runner, old.replace(repr(str(result)), "'result.txt'"), old)
        for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            run_git(self.cwd, ["config", key, value])
        self.git("add", "-A")
        self.git("commit", "-qm", "start")
        return self.cwd

    def edit(self, where: Path, change: object, **session: str) -> dict[str, object]:
        """The hook output after an agent's editing call in where that runs change first."""
        assert callable(change), f"an edit runs a function, not {change!r}"
        change()
        return self.send_hook("PostToolUse", tool_name="Write", cwd=str(where), **session)[0]

    def log(self, where: Path) -> list[str]:
        """The subjects of the commits in where, newest first."""
        return run_git(where, ["log", "--format=%s"]).split("\n")[:-1]

    def test_a_green_edit_is_committed_and_a_red_edit_is_discarded(self) -> None:
        where = self.start()
        self.send_hook("SessionStart", cwd=str(where))
        self.assertNotIn("additionalContext", json.dumps(self.edit(where, lambda: write(where / "notes.txt", "kept"))))
        self.assertEqual(self.log(where)[0], "tcr: notes.txt")
        told = self.edit(where, lambda: (write(where / "result.txt", "RESULT: FAIL", "RESULT: PASS"), write(where / "scratch.txt", "new")))
        self.assertIn("discarded", told["hookSpecificOutput"]["additionalContext"])
        self.assertIn("RESULT: FAIL", told["hookSpecificOutput"]["additionalContext"])
        self.assertIn("smaller step", told["hookSpecificOutput"]["additionalContext"])
        self.assertIn("Red: fixture", told["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(read(where / "result.txt"), "RESULT: PASS")
        self.assertFalse((where / "scratch.txt").exists())
        self.assertEqual(self.log(where)[:2], ["tcr: notes.txt", "start"])
        self.assertEqual(self.send_hook("Stop", cwd=str(where))[0], {})

    def test_a_dirty_workspace_at_the_start_keeps_tcr_off(self) -> None:
        where = self.start()
        write(where / "mine.txt", "my work")
        told, _ = self.send_hook("SessionStart", cwd=str(where))
        self.assertIn("TCR is off", told["hookSpecificOutput"]["additionalContext"])
        self.edit(where, lambda: write(where / "result.txt", "RESULT: FAIL", "RESULT: PASS"))
        self.assertEqual((read(where / "mine.txt"), read(where / "result.txt")), ("my work", "RESULT: FAIL"))

    def writing_check(self, statement: str) -> None:
        """Commits a check that runs statement, a write of its own, before it reports."""
        runner = self.cwd / "check.py"
        old = read(runner)
        write(runner, old.replace("print(Path(", f"{statement}; print(Path(", 1), old)
        self.git("add", "-A")
        self.git("commit", "-qm", "writing check")

    def test_an_agent_cannot_turn_tcr_off_by_editing_the_config(self) -> None:
        where = self.start()
        self.send_hook("SessionStart", cwd=str(where))
        config = where / ".overwatch.json"
        told = self.edit(where, lambda: write(config, json.dumps({}), read(config)))
        self.assertIn(".overwatch.json changed", told["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(json.loads(read(config))["mode"], "tcr")
        self.edit(where, lambda: write(where / "result.txt", "RESULT: FAIL", "RESULT: PASS"))
        self.assertEqual(read(where / "result.txt"), "RESULT: PASS")

    def test_a_resumed_session_keeps_the_decision_of_its_start(self) -> None:
        where = self.start()
        self.send_hook("SessionStart", cwd=str(where))
        write(where / "mine.txt", "work")
        self.send_hook("SessionStart", cwd=str(where), source="resume")
        self.edit(where, lambda: write(where / "result.txt", "RESULT: FAIL", "RESULT: PASS"))
        self.assertEqual((where / "mine.txt").exists(), False)
        self.assertEqual(read(where / "result.txt"), "RESULT: PASS")

    def test_a_check_that_changes_a_tracked_file_keeps_tcr_off_and_says_why(self) -> None:
        where = self.start()
        self.writing_check("Path('result.txt').touch()")
        told, _ = self.send_hook("SessionStart", cwd=str(where))
        self.assertIn("a check changes files", told["hookSpecificOutput"]["additionalContext"])

    def test_a_file_written_while_the_checks_ran_counts_as_red(self) -> None:
        where = self.start()
        self.writing_check("Path(f'late-{time.time_ns()}.txt').write_text('x') if Path('notes.txt').exists() else None")
        self.send_hook("SessionStart", cwd=str(where))
        told = self.edit(where, lambda: write(where / "notes.txt", "never committed"))
        self.assertIn("files changed while the checks ran", told["hookSpecificOutput"]["additionalContext"])
        self.assertEqual((self.log(where)[0], (where / "notes.txt").exists()), ("writing check", False))


class TcrActedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cwd = Path(self.directory.name).resolve()
        run_git(self.cwd, ["init", "-q"])
        for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            run_git(self.cwd, ["config", key, value])
        put(self.cwd / "base.txt", "base")
        run_git(self.cwd, ["add", "-A"])
        run_git(self.cwd, ["commit", "-qm", "start"])

    def state(self, *reports: Report) -> State:
        """A state of a TCR session whose checks, run on the workspace as it is now, gave reports, from a passing start."""
        baseline = {report.name: First(False, (), "1 passed") for report in reports}
        return State(tcr=True, reports=reports, baseline=baseline, fingerprint=fingerprint(self.cwd))

    def commits(self) -> list[str]:
        """The subject of each commit, newest first."""
        return run_git(self.cwd, ["log", "--format=%s"]).split("\n")[:-1]

    def test_a_read_only_command_commits_nothing(self) -> None:
        current = self.state(green_report())
        self.assertEqual(tcr.acted(current, self.cwd), tcr.Verdict(current))
        self.assertEqual(self.commits(), ["start"])

    def test_a_failure_told_before_the_edit_is_still_told_after_the_discard(self) -> None:
        put(self.cwd / "base.txt", "broken")
        old = replace(self.state(red_report()), told="test_a failed earlier")
        verdict = tcr.acted(old, self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertEqual(read(self.cwd / "base.txt"), "base")
        self.assertIsNone(tcr.unheard(Read(old, verdict.state, True), verdict).old.told)

    def test_a_failed_commit_counts_as_red_and_the_edit_is_discarded(self) -> None:
        hook = self.cwd / ".git" / "hooks" / "pre-commit"
        put(hook, "#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        put(self.cwd / "notes.txt", "never committed")
        verdict = tcr.acted(self.state(green_report()), self.cwd)
        self.assertTrue(verdict.state.tcr and verdict.reverted)
        self.assertIn("the commit failed", verdict.text or "")
        self.assertFalse((self.cwd / "notes.txt").exists())

    def test_a_git_failure_is_told_and_tcr_stays_on_until_git_works_again(self) -> None:
        lock = self.cwd / ".git" / "index.lock"
        put(lock, "")
        put(self.cwd / "base.txt", "broken")
        current = self.state(red_report())
        told = tcr.acted(current, self.cwd)
        self.assertTrue(told.state.tcr and not told.reverted)
        self.assertIn("could not finish with git", told.text or "")
        remove_file(lock)
        self.assertTrue(tcr.acted(told.state, self.cwd).reverted)
        self.assertEqual(read(self.cwd / "base.txt"), "base")

    def test_a_start_is_refused_when_git_has_no_name_and_email_to_commit_with(self) -> None:
        for key in ("user.name", "user.email"):
            run_git(self.cwd, ["config", "--unset", key])
        run_git(self.cwd, ["config", "user.useConfigOnly", "true"])
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}):
            why = tcr.refusal(self.cwd)
        self.assertIn("name and email", why or "")

    def test_a_renamed_file_is_committed_under_its_new_name(self) -> None:
        put(self.cwd / "a.c", "x")
        put(self.cwd / "Util.py", "y")
        run_git(self.cwd, ["add", "-A"])
        run_git(self.cwd, ["commit", "-qm", "files"])
        run_git(self.cwd, ["mv", "a.c", "b.c"])
        run_git(self.cwd, ["mv", "Util.py", "Other.py"])
        verdict = tcr.acted(self.state(green_report()), self.cwd)
        self.assertFalse(verdict.reverted)
        self.assertEqual(self.commits()[0], "tcr: Other.py, b.c")

    def test_a_nested_repository_that_git_cannot_remove_is_named_in_the_notice(self) -> None:
        put(self.cwd / "base.txt", "broken")
        run_git(self.cwd, ["init", "-q", "vendor"])
        verdict = tcr.acted(self.state(red_report()), self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertEqual(read(self.cwd / "base.txt"), "base")
        self.assertIn("left these paths in the workspace: vendor/", verdict.text or "")
        self.assertNotIn("are gone", verdict.text or "")

    def test_a_clean_that_fails_after_the_reset_is_told_as_a_partial_discard(self) -> None:
        put(self.cwd / "base.txt", "broken")
        locked = self.cwd / "locked"
        put_in_new_directory(locked, "f.txt", "kept")
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        verdict = tcr.acted(self.state(red_report()), self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertEqual(read(self.cwd / "base.txt"), "base")
        self.assertIn("locked/f.txt", verdict.text or "")
        self.assertNotIn("Nothing was lost", verdict.text or "")

    def test_a_change_to_the_config_counts_as_red(self) -> None:
        put(self.cwd / ".overwatch.json", "{}")
        verdict = tcr.acted(self.state(green_report()), self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertIn(".overwatch.json changed", verdict.text or "")

    def test_a_new_commit_upstream_does_not_count_as_a_failure_of_the_edit(self) -> None:
        put(self.cwd / "notes.txt", "kept")
        verdict = tcr.acted(self.state(green_report(), red_report("git", ("1 new commit",))), self.cwd)
        self.assertFalse(verdict.reverted)
        self.assertEqual(self.commits()[0], "tcr: notes.txt")

    def test_a_path_in_conflict_is_discarded_not_committed(self) -> None:
        run_git(self.cwd, ["checkout", "-qb", "other"])
        put(self.cwd / "base.txt", "theirs")
        run_git(self.cwd, ["commit", "-qam", "theirs"])
        run_git(self.cwd, ["checkout", "-q", "-"])
        put(self.cwd / "base.txt", "ours")
        run_git(self.cwd, ["commit", "-qam", "ours"])
        run_git(self.cwd, ["merge", "other"], check=False)
        before = self.commits()
        verdict = tcr.acted(self.state(green_report()), self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertEqual(self.commits(), before)
        self.assertFalse((self.cwd / ".git" / "MERGE_HEAD").exists())

    def test_a_check_that_timed_out_counts_as_red_and_the_agent_is_told_it_was_too_slow(self) -> None:
        put(self.cwd / "base.txt", "slow")
        verdict = tcr.acted(self.state(red_report(failures=(TIMED_OUT,))), self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertIn("Timed out: python", verdict.text or "")
        self.assertIn("finish fast", verdict.text or "")
        self.assertEqual(read(self.cwd / "base.txt"), "base")

    def test_a_workspace_that_changed_during_the_checks_counts_as_red_at_once(self) -> None:
        put(self.cwd / "notes.txt", "checked")
        current = self.state(green_report())
        put(self.cwd / "late.txt", "written during the run")
        verdict = tcr.acted(current, self.cwd)
        self.assertTrue(verdict.reverted)
        self.assertIn("files changed while the checks ran", verdict.text or "")
        self.assertFalse((self.cwd / "late.txt").exists())

    def test_a_clean_start_is_refused_when_a_check_timed_out_on_it(self) -> None:
        undecided = replace(self.state(red_report(failures=(TIMED_OUT,))), tcr=None)
        verdict = tcr.started(undecided, self.cwd)
        self.assertFalse(verdict.state.tcr)
        self.assertIn("timed out on the clean workspace", verdict.text or "")
        self.assertTrue(tcr.started(replace(undecided, reports=(green_report(),)), self.cwd).state.tcr)


if __name__ == "__main__":
    unittest.main()
