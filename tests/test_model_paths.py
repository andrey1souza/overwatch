"""Replay TLC expectations through the command hook and its stream reader."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from daemons import stop_daemons
from paths import ROOT
from discovery import TABLE
import client
import engine
from reading import last_build, read_report

TRACES = json.loads((ROOT / 'tests/fixtures/model-traces.json').read_text())
CHECK_TRACES = [trace for trace in TRACES if trace['kind'] == 'check']
assert CHECK_TRACES, 'tests/fixtures/model-traces.json has no check traces to replay; regenerate it from the model'
ZIG = TABLE['watchers'][0]


def build_output(failures: list[str]) -> str:
    """Runner bytes for the model's named failures, without interpreting their meaning."""
    body = ''.join(f"error: '{name}' failed:\n" for name in failures)
    summary = (f'Build Summary: 2/3 steps succeeded (1 failed); 0/{len(failures)} tests passed ({len(failures)} failed)\n'
               if failures else 'Build Summary: 3/3 steps succeeded; 1/1 tests passed\n')
    assert all(f"'{name}'" in body for name in failures), f'Fixture body {body!r} lost failures {failures}'
    assert summary.endswith('\n'), f'Fixture summary {summary!r} needs a complete line'
    return body + summary


class CommandReplay:
    """Real file-backed hook state; only the runner is replaced with controlled process output."""
    def __init__(self, directory: Path, trace: dict) -> None:
        directory.mkdir()
        self.project = directory.resolve() / 'project'
        self.project.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.project)], check=True)
        (self.project / '.git/HEAD').write_text('a' * 40 + '\n')
        (self.project / 'build.zig').write_text('version 0')
        # The fake check prints the planned result and exits, as its full suite and as its watch command, which the
        # daemon starts again for each settled request; a short settle keeps the replay quick.
        check = ['sh', '-c', 'cat result; if [ -f overlap ]; then echo changed > build.zig; rm overlap; fi']
        (self.project / '.overwatch.json').write_text(json.dumps({'baseline': check, 'argv': check, 'settle': 0.05, 'watchers': {'git': {'enabled': False}}, 'gate': {'protected_actions': [{'tool': 'Publish'}]}}))
        self.data = Path(client.data_root(str(directory / 'data')))
        self.trace = trace
        self.version = 0
        self.first = True
        self.output = ''
        self.overlap = False
        assert self.project.is_dir(), f'No fixture project at {self.project}'
        assert self.data != self.project, f'Hook state {self.data} must stay outside the project fingerprint'

    def event(self, name: str, tool: str = '') -> dict:
        event = engine.Event(name, 'model', str(self.project), tool, {})
        with patch.dict('os.environ', {'PATH': '/usr/bin:/bin'}):
            return engine.process_event(event, self.data)

    def step(self, action: str) -> dict | None:
        if action == 'Edit':
            # Codex runs an editing tool's PreToolUse before the tool itself, as the agent starts its edit.
            self.event('PreToolUse', 'Edit')
        if action in ('Edit', 'Move', 'Outside'):
            self.version += 1
            self.overlap = self.first and 'during initial check' in self.trace['name']
            if not self.overlap:
                (self.project / 'build.zig').write_text(f'version {self.version}')
            if action == 'Move':
                (self.project / '.git/HEAD').write_text('b' * 40 + '\n')
        if action == 'Build':
            self.output = build_output(self.trace['truth'][self.version])
            (self.project / 'result.next').write_text(self.output)
            (self.project / 'result.next').replace(self.project / 'result')
            if self.overlap:
                (self.project / 'overlap').touch()
        if action == 'Read':
            result = self.event('SessionStart' if self.first else 'PostToolUse', 'Edit')
            self.first = False
            return result
        if action == 'Complete':
            return self.event('Stop')
        return None


class TraceReplayCase(unittest.TestCase):
    """Replays check traces through the command hook; CommandHookReplayTests gives it a test for each trace."""

    def setUp(self) -> None:
        """Own all replay projects through unittest's cleanup lifecycle."""
        # Under /tmp, since the daemon's Unix socket lives in each replay's data directory.
        self.temporary = tempfile.TemporaryDirectory(dir='/tmp', prefix='owm')
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        assert self.directory.is_dir(), f'Missing replay root {self.directory}'
        assert not any(self.directory.iterdir()), f'Replay root {self.directory} must start empty'

    def replay_trace(self, trace: dict) -> None:
        """Replays one check trace through real commands and persisted hook state, which must follow the model's
        baseline and guard decisions; its daemon stops as the replay ends."""
        assert trace['kind'] == 'check', f"{trace['name']} is a {trace['kind']} trace; only check traces replay through the hook"
        replay = CommandReplay(self.directory / 'replay', trace)
        try:
            self.check_replay(replay)
        finally:
            stop_daemons(replay.data)

    def check_replay(self, replay: 'CommandReplay') -> None:
        """Replays each event of replay's trace, and after each hook checks its guard and saved failures."""
        trace = replay.trace
        for index, action in enumerate(trace['events'], 1):
            output = replay.step(action)
            if output is None:
                continue
            expected = trace['expected'][index]
            if 'during initial check' in trace['name'] and expected['guarded']:
                self.assertNotIn('inherited backlog', json.dumps(output), trace['name'])
            if action == 'Complete':
                self.assertEqual(output.get('decision') == 'block', expected['guarded'], (trace['name'], index))
            published = replay.event('PreToolUse', 'Publish')
            self.assertEqual(published.get('hookSpecificOutput', {}).get('permissionDecision') == 'deny', expected['guarded'], (trace['name'], index))
            with engine.locked(engine.state_path(engine.Event('', 'model', '', '', {}), replay.project, replay.data), replay.data) as session:
                state = engine.load_state(session)
            self.assertEqual(list(state.reports[0].failures), expected['failures'], (trace['name'], index))

class ModelPathsTests(unittest.TestCase):
    def test_command_reader_uses_latest_complete_build(self) -> None:
        """Raw chunks select only the newest completed build and retain the next build's prefix."""
        for trace in TRACES:
            with self.subTest(trace=trace['name']):
                for index, report, partial_read in reader_steps(trace):
                    if partial_read:
                        self.assertIsNone(report, trace['name'])
                    else:
                        self.assertIsNotNone(report, trace['name'])
                        self.assertEqual(list(report.failures), trace['expected'][index]['failures'], trace['name'])


def replay_test(trace: dict):
    """The test method replaying trace, one a trace, so a parallel runner spreads the replays across its workers."""
    assert trace['kind'] == 'check' and trace['name'], f'replay_test was given {trace!r}; give it a named check trace'

    def replays_its_trace(case: TraceReplayCase) -> None:
        case.replay_trace(trace)

    replays_its_trace.__doc__ = f"The command hook follows the model through: {trace['name']}"
    assert replays_its_trace.__doc__.endswith(trace['name']), f"the replay of {trace['name']} is documented as {replays_its_trace.__doc__!r}"
    return replays_its_trace


CommandHookReplayTests = type('CommandHookReplayTests', (TraceReplayCase,), {
    f'test_command_hook_sequence_{number:03d}': replay_test(trace) for number, trace in enumerate(CHECK_TRACES)
})
assert len(CHECK_TRACES) > 0, f'model-traces.json has {len(CHECK_TRACES)} check traces among its {len(TRACES)}; regenerate it from the model'


def reader_steps(trace: dict):
    """Feed the model's external byte events into the production reader."""
    version, pending, partial = 0, '', ''
    for index, action in enumerate(trace['events'], 1):
        if action in ('Edit', 'Move', 'Outside'):
            version += 1
        built, _, stale = action.partition('@')
        if built in ('Build', 'Partial', 'PartialSummary'):
            text = build_output(trace['truth'][int(stale) if stale else version])
            body, summary = text.split('Build Summary:', 1)
            pending += body if built == 'Partial' else body + 'Build Summary:' if built == 'PartialSummary' else summary if partial == 'PartialSummary' else ('Build Summary:' + summary if partial else text)
            partial = '' if built == 'Build' else built
        if action in ('Read', 'Poll'):
            lines = pending[:pending.rfind('\n') + 1]
            report = read_report(ZIG, lines)
            yield index, report, action == 'Poll'
            if report is not None:
                pending = last_build(ZIG, lines)[1] + pending[len(lines):]
