"""Editing .overwatch.json while the daemon runs: a watcher whose command or settings change is stopped and started on
the new ones before the next result is read, and a watcher whose settings did not change keeps running.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import sys
import unittest

import paths
import asking
from daemon_case import DaemonCase
from daemons import eventually, is_running

assert str(paths.ROOT / "engine") in sys.path, f"{paths.ROOT / 'engine'} is not on sys.path {sys.path}; paths puts engine/ there so asking imports by name"

# A watch command that passes once and keeps watching.
PASSING = 'import time\nprint("RESULT: PASS", flush=True)\ntime.sleep(60)\n'


class ReconfiguredTests(DaemonCase):
    def test_a_changed_watch_command_restarts_its_watcher_on_the_new_one(self) -> None:
        self.serving(idle=10)
        first = self.watcher_pid()
        self.assertEqual(self.settled(), ["RESULT: FAIL"])
        self.override(argv=[sys.executable, "-c", PASSING])
        self.assertEqual(self.settled(), ["RESULT: PASS"])
        self.assertFalse(eventually(lambda: is_running(first), lambda running: not running))

    def test_a_changed_failure_pattern_restarts_its_watcher_reading_with_the_new_one(self) -> None:
        self.serving(idle=10)
        first = self.watcher_pid()
        [failing] = asking.latest(self.project, self.data, "settled")
        self.override(failed="PASS")
        [passing] = asking.latest(self.project, self.data, "settled")
        self.assertEqual((failing.failed, passing.failed, passing.summary), (True, False, "RESULT: FAIL"))
        self.assertNotEqual(self.watcher_pid(), first)

    def test_an_override_saved_unchanged_keeps_its_watcher_running(self) -> None:
        self.serving(idle=10)
        first = self.watcher_pid()
        self.assertEqual(self.settled(), ["RESULT: FAIL"])
        self.override()
        self.assertEqual(self.settled(), ["RESULT: FAIL"])
        self.assertEqual((self.watcher_pid(), is_running(first)), (first, True))


if __name__ == "__main__":
    unittest.main()
