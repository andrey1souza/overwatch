"""A host connecting to a project's daemon replaces one of an older release, so an upgrade takes effect at once, and
keeps one of a newer release, so hosts of two releases never take turns replacing each other's.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import paths
import client
import daemon
from daemon_case import DaemonCase
from daemons import eventually, stop_daemons


class ReleaseTests(DaemonCase):
    def release_of(self, version: str) -> Path:
        """A copy of this engine as release version installs it: its engine, its watchers.json and a package.json
        giving version, so its daemon says it runs that release."""
        assert client.version_of(version), f"release_of was given {version!r}; give numbers such as 0.4.22"
        release = Path(self.temporary.name) / f"release-{version}"
        shutil.copytree(paths.ROOT / "engine", release / "engine", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(paths.ROOT / "watchers.json", release / "watchers.json")
        (release / "package.json").write_text(json.dumps({"version": version}))
        assert (release / "engine" / "daemon.py").is_file(), f"{release} holds no engine/daemon.py to serve from"
        return release

    def serving_release(self, release: Path) -> int:
        """Starts release's daemon for the project, as a host of that release starts one, and its process id once
        it holds the project's lock and listens."""
        server = subprocess.Popen([sys.executable, str(release / "engine" / "daemon.py"), "serve", str(self.project), "--data", str(self.data)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        eventually(lambda: Path(client.socket_path(self.project, self.data)).exists(), bool)
        assert self.daemon_pid() == server.pid, f"the project's lock names {self.daemon_pid()}, not {release.name}'s daemon {server.pid}"
        return server.pid

    def test_connecting_from_a_newer_release_replaces_an_older_releases_daemon(self) -> None:
        self.addCleanup(stop_daemons, self.data)
        older = self.serving_release(self.release_of("0.0.1"))
        found = json.loads(self.connect(self.project))
        self.assertEqual(found["socket"], client.socket_path(self.project, self.data))
        self.assertNotEqual(self.daemon_pid(), older)
        self.assertEqual(daemon.ask(self.project, self.data, {"op": "latest"})["version"], client.engine_version())

    def test_a_newer_releases_daemon_is_kept_by_an_older_host(self) -> None:
        newer = self.serving_release(self.release_of("999.0.0"))
        found = json.loads(self.connect(self.project))
        self.assertEqual(found["socket"], client.socket_path(self.project, self.data))
        self.assertEqual((daemon.ask(self.project, self.data, {"op": "latest"})["version"], self.daemon_pid()), ("999.0.0", newer))

    def test_a_daemon_too_old_to_give_its_version_is_older_than_every_release(self) -> None:
        self.assertTrue(client.is_outdated({"reports": []}))
        self.assertLess(client.version_of(None), client.version_of("0.0.1"))
        self.assertLess(client.version_of("0.4.9"), client.version_of("0.4.10"))
        self.assertFalse(client.is_outdated({"reports": [], "version": client.engine_version()}))


if __name__ == "__main__":
    unittest.main()
