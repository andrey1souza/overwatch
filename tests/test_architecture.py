"""How overwatch's parts fit together, which no one behaviour test pins down: each host's adapter hands every event to
the project's daemon, which alone runs the engine, and none starts the engine to answer an event.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import re
import unittest

import paths

# A Python script a JavaScript client resolves beside itself, which is the only way it can find one to start.
RESOLVED_SCRIPT = re.compile(r"new URL\(\"\./([\w-]+\.py)\"")


def source(relative: str) -> str:
    """The text of the file at relative, a path inside the repository."""
    path = paths.ROOT / relative
    assert path.is_file(), f"{relative} is not a file in {paths.ROOT}; name a source file of overwatch"
    text = path.read_text()
    assert text.strip(), f"{relative} is empty; it should hold an adapter's source"
    return text


class ArchitectureTests(unittest.TestCase):
    def test_the_in_process_hosts_ask_the_daemon_instead_of_starting_the_engine(self) -> None:
        checker = source("engine/check.js")
        self.assertEqual(RESOLVED_SCRIPT.findall(checker), ["daemon.py"])
        self.assertIn("node:net", checker)

    def test_the_in_process_adapters_start_no_process_of_their_own(self) -> None:
        for adapter in ("integrations/opencode.js", "integrations/pi.js"):
            with self.subTest(adapter=adapter):
                self.assertNotIn("child_process", source(adapter))


if __name__ == "__main__":
    unittest.main()
