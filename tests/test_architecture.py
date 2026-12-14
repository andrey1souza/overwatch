"""How overwatch's parts fit together, which no one behaviour test pins down: each host's adapter hands every event to
the project's daemon, which alone runs the engine, and none starts the engine to answer an event.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import ast
import json
import os
import re
import statistics
import subprocess
import sys
import time
import unittest

import paths
from daemons import data_directory

# A Python script a JavaScript client resolves beside itself, which is the only way it can find one to start.
RESOLVED_SCRIPT = re.compile(r"new URL\(\"\./([\w-]+\.py)\"")
# The modules engine/client.py may import: the standard library's quick ones, so a command hook that loads it starts
# about as fast as Python does.
CLIENT_MODULES = {"__future__", "fcntl", "hashlib", "json", "os", "signal", "socket", "subprocess", "sys", "time"}
# A call the Claude Code plugin makes on $, the runtime that is its only way to reach anything outside itself.
ENGINE_CALL = re.compile(r"\$\.(\w+)\.(\w+)")
# What the Claude Code plugin may ask of its runtime: connect to the daemon and ask it over its socket, and tell the
# agent and the person what it answers. Starting a watcher, or reading a project's files, is the daemon's.
CLAUDE_CALLS = {"clock.after", "clock.sleep", "http.fetch", "plugin.root", "process.run", "prompt.submit", "session.append",
                "session.cwd", "session.id", "ui.status", "ui.toast"}
# A Python script the Claude Code plugin names in the plugin's engine directory.
ENGINE_SCRIPT = re.compile(r"/engine/([\w-]+\.py)")
# A file the engine reads to find a project's watchers, which only the daemon may read.
ENGINE_FILES = re.compile(r"watchers\.json|\.overwatch\.json")
# How the Neovim plugin starts a process, which it does only to ask daemon.py connect where the daemon answers.
NVIM_PROCESS = re.compile(r"\bvim\.system\b|\bvim\.fn\.(?:jobstart|system)\b|\bvim\.uv\.spawn\b|\bio\.popen\b")
# How much longer than a bare Python start a Codex hook may take to answer an event its warm daemon answers at once.
# Measured on an M-series Mac: Python starts in 15ms and the hook answers in 35ms, against 90ms when the hook loaded
# the engine itself.
HOOK_BUDGET_SECONDS = 0.04
# How many times each is timed; the median is compared, so one slow start does not decide it.
RUNS = 11


def source(relative: str) -> str:
    """The text of the file at relative, a path inside the repository."""
    path = paths.ROOT / relative
    assert path.is_file(), f"{relative} is not a file in {paths.ROOT}; name a source file of overwatch"
    text = path.read_text()
    assert text.strip(), f"{relative} is empty; it should hold an adapter's source"
    return text


def imported(relative: str) -> set[str]:
    """The top-level name of every module the Python file at relative imports, wherever in the file it does."""
    tree = ast.parse(source(relative), relative)
    names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert all(name.isidentifier() for name in names), f"{relative} imports {names}, which are not all module names"
    assert isinstance(tree, ast.Module), f"{relative} did not parse as a module"
    return names


def median_seconds(argv: list[str], stdin: str, env: dict[str, str]) -> float:
    """The median time, over RUNS runs, argv takes to answer stdin and exit successfully."""
    assert argv and RUNS % 2 == 1, f"time {argv} an odd number of times, not {RUNS}, so the median is one run"
    times = []
    for _ in range(RUNS):
        started = time.perf_counter()
        subprocess.run(argv, input=stdin, env=env, capture_output=True, text=True, check=True, timeout=30)
        times.append(time.perf_counter() - started)
    assert len(times) == RUNS, f"timed {len(times)} runs of {argv}, not {RUNS}"
    return statistics.median(times)


def warm_codex_hook(test: unittest.TestCase) -> tuple[list[str], str, dict[str, str]]:
    """The Codex hook's command, an unprotected PreToolUse event from a git project whose only watcher passes at once,
    and the environment to run it in, once the hook has answered that event, so the project's daemon is running."""
    project, data = data_directory(test), data_directory(test)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / ".overwatch.json").write_text(json.dumps({
        "name": "fixture", "baseline": [sys.executable, "-c", "print('RESULT: PASS')"], "summary": "^RESULT:.*$",
        "failed": "FAIL", "watchers": {"zanity": {"enabled": False}, "git": {"enabled": False}}}))
    event = json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(project), "tool_name": "Read", "tool_input": {}})
    env = {**os.environ, "PLUGIN_DATA": str(data)}
    hook = [sys.executable, str(paths.ROOT / "integrations" / "codex.py")]
    answer = subprocess.run(hook, input=event, env=env, capture_output=True, text=True, check=True, timeout=30)
    assert json.loads(answer.stdout) == {}, f"the hook answered an unprotected Read with {answer.stdout}; it should say nothing"
    assert any(data.glob("daemon-*.lock")), f"the hook started no daemon in {data}"
    return hook, event, env


class ArchitectureTests(unittest.TestCase):
    def test_the_in_process_hosts_ask_the_daemon_instead_of_starting_the_engine(self) -> None:
        checker = source("engine/check.js")
        self.assertEqual(RESOLVED_SCRIPT.findall(checker), ["daemon.py"])
        self.assertIn("node:net", checker)

    def test_the_in_process_adapters_start_no_process_of_their_own(self) -> None:
        for adapter in ("integrations/opencode.js", "integrations/pi.js"):
            with self.subTest(adapter=adapter):
                self.assertNotIn("child_process", source(adapter))

    def test_the_claude_plugin_reaches_only_its_daemon(self) -> None:
        modules = sorted(path.relative_to(paths.ROOT).as_posix() for path in (paths.ROOT / "hooks").glob("*.ts"))
        calls = {f"{noun}.{verb}" for module in modules for noun, verb in ENGINE_CALL.findall(source(module))}
        self.assertLessEqual(calls, CLAUDE_CALLS)
        self.assertIn("http.fetch", calls)
        self.assertEqual({script for module in modules for script in ENGINE_SCRIPT.findall(source(module))}, {"daemon.py"})

    def test_the_neovim_plugin_reaches_only_its_daemon(self) -> None:
        modules = sorted(path.relative_to(paths.ROOT).as_posix() for path in (paths.ROOT / "lua").rglob("*.lua"))
        self.assertEqual(modules, ["lua/overwatch/init.lua"])
        plugin = source("lua/overwatch/init.lua")
        self.assertEqual(set(ENGINE_SCRIPT.findall(plugin)), {"daemon.py"})
        self.assertEqual(len(NVIM_PROCESS.findall(plugin)), 1)
        self.assertIn("new_pipe", plugin)
        self.assertIsNone(ENGINE_FILES.search(plugin))

    def test_the_codex_hook_loads_only_the_client_of_the_daemon(self) -> None:
        self.assertEqual(imported("integrations/codex.py") - {"__future__", "sys", "os"}, {"client"})
        self.assertLessEqual(imported("engine/client.py"), CLIENT_MODULES)

    def test_the_codex_hook_answers_within_its_budget_of_a_bare_python_start(self) -> None:
        hook, event, env = warm_codex_hook(self)
        bare = median_seconds([sys.executable, "-c", "pass"], "", env)
        self.assertLess(median_seconds(hook, event, env), bare + HOOK_BUDGET_SECONDS)

if __name__ == "__main__":
    unittest.main()
