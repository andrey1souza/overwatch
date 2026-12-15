"""The daemon's timeout clock follows the result model's watcher on every watch trace and every walk the model took."""
from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

import paths
from model_traces import MODEL_TIMEOUT
from records import Report
from watching import Watching

TRACES = json.loads((paths.ROOT / "tests/fixtures/model-traces.json").read_text())
WALKS = json.loads((paths.ROOT / "tests/fixtures/model-walks.json").read_text())
MODEL_SECOND = 1.0
TIMEOUT_SECONDS = MODEL_TIMEOUT * MODEL_SECOND + MODEL_SECOND / 2
OUTPUT_ACTIONS = {"Partial", "PartialSummary", "Quiet", "Chatter"}
EDIT_ACTIONS = {"Edit", "Outside", "Move"}
BUILD_ACTIONS = {"Build", "Build@0", "Build@1"}
NO_STIMULUS_ACTIONS = {"Edit", "Outside", "Move", "Absorb"}
UNOWNED_ACTIONS = {"Start", "Complete", "Flush", "Read", "Poll"}
WATCHER = {"name": "fixture", "argv": ["fixture"], "summary": "^RESULT:.*$", "failed": "FAIL", "timeout": TIMEOUT_SECONDS}
BUILD = Report(name="fixture", language="project", command="fixture", dir=None, summary="RESULT: PASS", failed=False,
               failures=(), environment=None, text="RESULT: PASS")


def chatter_steps(traces: list[dict]) -> int:
    return sum(action == "Chatter" for trace in traces for action in trace["events"])


class WatcherReplay:
    """One daemon watcher driven by a model trace: the activity it shows and the time its sampler reads are the
    replay's, so no process runs."""

    def __init__(self, project: Path) -> None:
        self.watching = Watching(WATCHER, project)
        self.chunks = 0
        self.files = 0
        self.now = 0.0
        self.watching.activity = lambda: (self.chunks, "")
        self.watching.tree = lambda: str(self.files)
        self.watching.begin(self.now, self.watching.tree())

    def step(self, action: str) -> None:
        """Gives the daemon what the model's action does to the watcher: output, a build report, a change to the project's
        files, or time."""
        if action in EDIT_ACTIONS:
            self.files += 1
        if action in OUTPUT_ACTIONS:
            self.chunks += 1
        if action in BUILD_ACTIONS:
            self.chunks += 1
            self.watching.publish(BUILD)
        if action == "Tick":
            self.now += MODEL_SECOND
        if action == "Timeout":
            self.now = self.watching.began + TIMEOUT_SECONDS
        self.watching.sample(self.now)

    def state(self, expected: dict) -> dict:
        """The daemon's busy, elapsed and published count, as the model keeps them. Elapsed counts only while a build
        runs."""
        elapsed = self.watching.elapsed if expected["busy"] else expected["elapsed"]
        return {"busy": self.watching.busy, "elapsed": elapsed, "produced": self.watching.published()}


class DaemonModelTests(unittest.TestCase):
    def replay(self, traces: list[dict]) -> tuple[list[str], Counter, Counter]:
        """Each departure of the daemon's clock from the model's watcher over traces, and the actions replayed and skipped."""
        departures: list[str] = []
        replayed: Counter = Counter()
        skipped: Counter = Counter()
        with tempfile.TemporaryDirectory() as directory:
            for trace in traces:
                replay = WatcherReplay(Path(directory))
                if replay.state(trace["watcher"][0]) != trace["watcher"][0]:
                    departures.append(f"{trace['name']} at Init: {replay.state(trace['watcher'][0])} not {trace['watcher'][0]}")
                for index, action in enumerate(trace["events"], 1):
                    (skipped if action in UNOWNED_ACTIONS else replayed)[action] += 1
                    if action not in UNOWNED_ACTIONS:
                        replay.step(action)
                    expected = trace["watcher"][index]
                    if replay.state(expected) != expected:
                        departures.append(f"{trace['name']} step {index} {action}: {replay.state(expected)} not {expected}")
        assert not (set(replayed) | set(skipped)) - (OUTPUT_ACTIONS | BUILD_ACTIONS | NO_STIMULUS_ACTIONS | UNOWNED_ACTIONS | {"Tick", "Timeout"}), f"actions {sorted(set(replayed) | set(skipped))} include one the replay does not know"
        return departures, replayed, skipped

    def check(self, traces: list[dict], label: str) -> list[str]:
        departures, replayed, skipped = self.replay(traces)
        steps = sum(len(trace["events"]) for trace in traces)
        print(f"{label}: {sum(replayed.values())} of {steps} steps replayed {dict(replayed)}; {sum(skipped.values())} skipped as not the watcher's {dict(skipped)}")
        return departures

    def test_the_clock_follows_the_models_watcher_on_every_watch_trace(self) -> None:
        departures = self.check([trace for trace in TRACES if trace["kind"] == "watch"], "watch traces")
        self.assertEqual((len(departures), departures[:10]), (0, []))

    def test_the_clock_follows_the_models_watcher_on_every_walk(self) -> None:
        departures = self.check(WALKS, "walks")
        self.assertEqual((len(departures), departures[:10]), (0, []))

    def test_the_walks_hold_output_with_no_change_behind_it_for_the_replay_to_read_as_idle(self) -> None:
        self.assertGreater(chatter_steps(WALKS), 0, "no walk has the watcher print with no change behind it")


if __name__ == "__main__":
    unittest.main()
