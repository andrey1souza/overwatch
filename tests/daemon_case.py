"""A project whose only watcher is a fixture script, with a data directory for its daemon, for the daemon's tests.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

import paths
import client
import asking
import daemon
from daemons import eventually, fixture_project

# The fixture watcher: names its process, fails, then passes once the test lets it, and keeps running.
WATCH = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    Path(sys.argv[1]).write_text(str(os.getpid()))
    print("RESULT: FAIL", flush=True)
    while not Path(sys.argv[2]).exists():
        time.sleep(0.05)
    print("RESULT: PASS", flush=True)
    time.sleep(60)
    """
)


class DaemonCase(unittest.TestCase):
    """The fixture project and data directory each daemon test starts from, and how a test finds the project's daemon
    and connects to it as a host does. It has no test of its own."""

    def setUp(self) -> None:
        """A git project whose .overwatch.json runs the fixture watcher, and a short private data directory, since a
        Unix socket's path is limited to about a hundred bytes."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(tempfile.mkdtemp(dir="/tmp", prefix="ow")).resolve()
        self.addCleanup(shutil.rmtree, self.data)
        self.pid = Path(self.temporary.name) / "watcher.pid"
        self.fixed = Path(self.temporary.name) / "fixed"
        self.other = Path(self.temporary.name) / "other.py"
        self.result = Path(self.temporary.name) / "result.txt"
        self.parent = Path(self.temporary.name) / "parent.pid"
        script = Path(self.temporary.name) / "watch.py"
        script.write_text(WATCH)
        self.project = fixture_project(Path(self.temporary.name), [sys.executable, str(script), str(self.pid), str(self.fixed)], {"name": "fixture"})
        assert self.data.is_dir() and not any(self.data.iterdir()), f"data directory {self.data} does not start empty"

    def daemon_pid(self) -> int:
        """The process id the project's daemon wrote into the lock it holds."""
        lock = Path(client.socket_path(self.project, self.data)).with_suffix(".lock")
        return int(eventually(lambda: lock.read_text().strip() if lock.exists() else "", bool))

    def connect(self, cwd: Path, data: str | None = None) -> str:
        """What daemon.py connect prints for cwd, with data as its data directory, the test's unless given."""
        script = paths.ROOT / "engine" / "daemon.py"
        result = subprocess.run([sys.executable, str(script), "connect", str(cwd), "--data", data or str(self.data)],
                                capture_output=True, text=True, timeout=30, check=True)
        assert result.stdout.endswith("\n"), f"daemon.py connect printed {result.stdout!r}, not a line"
        return result.stdout

    def serving(self, idle: float) -> threading.Thread:
        """A daemon for the project on a thread of the test's, once its socket answers."""
        thread = threading.Thread(target=daemon.serve, args=(self.project, self.data, idle), daemon=True)
        thread.start()
        eventually(lambda: Path(client.socket_path(self.project, self.data)).exists(), bool)
        return thread

    def summaries(self) -> list[str]:
        return [report.summary for report in asking.latest(self.project, self.data)]

    def watcher_pid(self) -> int:
        """The fixture watcher's process id, once it has started."""
        return int(eventually(lambda: self.pid.read_text() if self.pid.exists() else "", bool))

    def override(self, **fields: object) -> None:
        """Changes the project's .overwatch.json fields, as a person editing it mid-session would."""
        override = {**json.loads((self.project / ".overwatch.json").read_text()), **fields}
        (self.project / ".overwatch.json").write_text(json.dumps(override))
        assert all(override[name] == value for name, value in fields.items()), f"the override {override} lost {fields}"

    def settled(self) -> list[str]:
        return [report.summary for report in asking.latest(self.project, self.data, "settled")]
