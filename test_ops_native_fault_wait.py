from contextlib import contextmanager
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parent / 'ops' / 'ops-native-fault-wait.py'
STAMP = '2026-12-02T01:02:03.456Z'
FAULT = {'state': 'fault', 'operation': 'invoke'}
BLOCKED = {'state': 'blocked', 'reason': 'native-attachment'}
ATTACHED = {'state': 'attached'}


def row(event, *, at=STAMP):
    return {'at': at, 'pid': 42, 'event': event}


def wire(event, **fields):
    return json.dumps(row(event, **fields)).encode() + b'\n'


class NativeFaultWaitTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'native-dispatch-events.jsonl'
        self.state = self.root / 'ops-state.json'
        self.archive = self.root / 'native-dispatch-events.before-rotation'
        self.source.touch()

    def argv(self, *args):
        return [sys.executable, '-B', SCRIPT, '--state', self.state, *args]

    def cli(self, *args, ok=True):
        result = subprocess.run(self.argv(*args), capture_output=True, text=True, timeout=8)
        if not ok:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stdout, '')
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        return json.loads(result.stdout) if result.stdout else None

    def initialize(self, offset=0, **kwargs):
        return self.cli('init', '--source', self.source, '--offset', str(offset), **kwargs)

    def append(self, *records):
        with self.source.open('ab') as out:
            out.write(b''.join(records))

    def child(self):
        child = subprocess.Popen(self.argv('wait'), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)

        def cleanup():
            if child.poll() is None:
                child.kill()
            if not child.stdout.closed:
                child.communicate(timeout=3)

        self.addCleanup(cleanup)
        return child

    def await_condition(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail('waiter did not reach expected state')

    def test_inactive_lead_wakes_and_retains_only_the_redacted_fault(self):
        fault = {'state': 'fault', 'operation': 'lead-inactive', 'gap': 'L-meta-123'}
        self.initialize()
        self.append(wire({**fault, 'run': '/private/run', 'job': 'owned-job', 'agent': 'owned-lead'}))
        pending = self.cli('wait')
        self.assertEqual(pending['count'], 1)
        self.assertEqual(self.cli('pending'), {'id': pending['pending'], 'events': [row(fault)]})
        self.assertEqual(self.cli('ack', pending['pending']), {'ack': pending['pending']})
        self.assertIsNone(self.cli('pending'))

    def test_idle_wait_is_exclusive_and_wakes_only_on_complete_alert(self):
        dispatch = {'gap': 'L-fixture-gap', 'run': '/no/raw/path', 'job': 'j-123', 'agent': 'a-123'}
        self.append(wire(ATTACHED), wire({'state': 'policy', 'revision': 'e' * 64}),
                    wire({'state': 'dispatched', **dispatch}), wire({'state': 'stale', **dispatch}),
                    wire({'state': 'detached', 'reason': 'owner-changed'}))
        self.initialize()
        child = self.child()
        routine_size = self.source.stat().st_size
        self.await_condition(
            lambda: json.loads(self.state.read_bytes())['cursor']['offset'] == routine_size)
        self.assertIn('active waiter', self.cli('wait', ok=False))
        self.assertIn('active waiter', self.cli('ack', 'not-an-id', ok=False))
        self.assertIsNone(self.cli('pending'))
        partial = wire(BLOCKED)[:-1]
        self.append(partial)
        size = self.source.stat().st_size
        self.await_condition(lambda: json.loads(self.state.read_bytes())['cursor']['size'] == size)
        self.assertIsNone(child.poll())
        self.assertIsNone(self.cli('pending'))
        self.append(b'\n')
        stdout, stderr = child.communicate(timeout=8)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(stderr, '')
        pending = self.cli('pending')
        self.assertEqual(json.loads(stdout), {'pending': pending['id'], 'count': 1})
        self.assertEqual(pending['events'], [row(BLOCKED)])

    def test_explicit_overlap_durable_restart_exact_ack_and_physical_duplicates(self):
        before = wire({'state': 'fault', 'operation': 'status'})
        raw = wire({**FAULT, 'gap': 'L-fixture-gap', 'run': '/secret/path', 'job': 'private-job',
                    'agent': 'private-agent', 'cause': 'private text', 'unrelated': {'raw': 'private'}})
        nonmonotonic = '2026-01-01T00:00:00.000Z'
        self.append(before, raw, raw, wire(BLOCKED, at=nonmonotonic))
        self.assertIn('initialize explicitly', self.cli('wait', ok=False))
        self.assertIn('complete-line boundary', self.initialize(1, ok=False))
        self.assertFalse(self.state.exists())
        self.initialize(len(before))
        first = self.cli('wait')
        saved = self.state.read_bytes()
        self.assertEqual(first, self.cli('wait'))  # Fresh process after loss before ACK.
        self.assertIn('not the pending page', self.cli('ack', first['pending'] + '0', ok=False))
        self.assertIn('no automatic reset', self.initialize(0, ok=False))
        self.assertEqual(self.state.read_bytes(), saved)
        clean = row({**FAULT, 'gap': 'L-fixture-gap'})
        self.assertEqual(self.cli('pending'), {'id': first['pending'],
                         'events': [clean, clean, row(BLOCKED, at=nonmonotonic)]})
        self.assertNotIn(b'private', saved)
        self.assertNotIn(b'/secret/path', saved)
        self.assertEqual(first['count'], 3)
        self.assertEqual(self.cli('ack', first['pending']), {'ack': first['pending']})
        self.assertIsNone(self.cli('pending'))
        self.append(raw)
        second = self.cli('wait')
        self.assertEqual(second['count'], 1)
        self.assertNotEqual(first['pending'], second['pending'])
        self.assertIn('not the pending page', self.cli('ack', first['pending'], ok=False))
        self.assertEqual(self.cli('pending')['events'], [clean])

    def test_rename_consumes_old_tail_before_new_head_across_restarts(self):
        self.append(wire(FAULT))
        self.initialize()
        self.cli('ack', self.cli('wait')['pending'])
        self.append(wire(BLOCKED), wire(ATTACHED), wire(FAULT))
        self.source.rename(self.archive)
        new_fault = {'state': 'fault', 'operation': 'record'}
        self.append(wire(new_fault))
        tail = self.cli('wait')
        self.assertEqual(tail['count'], 2)
        self.assertEqual(self.cli('pending')['events'], [row(BLOCKED), row(FAULT)])
        self.assertEqual(self.cli('wait'), tail)
        self.cli('ack', tail['pending'])
        head = self.cli('wait')
        self.assertEqual(head['count'], 1)
        self.assertEqual(self.cli('pending')['events'], [row(new_fault)])
        self.cli('ack', head['pending'])
        self.archive.unlink()
        self.append(wire(FAULT))
        self.assertEqual(self.cli('wait')['count'], 1)
        self.assertEqual(self.cli('pending')['events'], [row(FAULT)])

    def test_retired_archive_unlinked_after_open_does_not_block_new_head(self):
        self.append(wire(ATTACHED))
        self.initialize()
        self.source.rename(self.archive)
        self.append(wire(FAULT))
        self.cli('ack', self.cli('wait')['pending'])
        self.append(wire(BLOCKED))
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state['retired']['name'], self.archive.name)
        examine = runpy.run_path(str(SCRIPT))['examine']
        open_regular = examine.__globals__['open_regular']

        @contextmanager
        def unlink_after_open(path, **kwargs):
            with open_regular(path, **kwargs) as fd:
                if path == self.archive:
                    self.assertIsNotNone(fd)
                    self.archive.unlink()
                yield fd

        with patch.dict(examine.__globals__, {'open_regular': unlink_after_open}):
            _, successor, events = examine(state)
        self.assertIsNone(successor)
        self.assertEqual(events, [row(BLOCKED)])

    def test_rotated_inode_late_write_blocks_further_delivery(self):
        self.append(wire(ATTACHED))
        self.initialize()
        self.source.rename(self.archive)
        self.append(wire(FAULT))
        self.cli('ack', self.cli('wait')['pending'])
        saved = self.state.read_bytes()
        with self.archive.open('ab') as out:
            out.write(wire(BLOCKED))
        self.append(wire(FAULT))
        self.assertIn('retired source received a late write', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)

    def test_missing_rotated_tail_refuses_replacement_without_advancing(self):
        self.append(wire(FAULT))
        self.initialize()
        self.cli('ack', self.cli('wait')['pending'])
        saved = self.state.read_bytes()
        self.append(wire(BLOCKED))
        self.source.rename(self.archive)
        self.append(wire(FAULT))
        self.archive.unlink()
        self.assertIn('continuity', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)

    def test_rotation_refuses_partial_tail_and_second_successor(self):
        self.append(wire(BLOCKED), wire(FAULT)[:-1])
        self.initialize()
        self.source.rename(self.archive)
        self.append(wire(FAULT))
        self.cli('ack', self.cli('wait')['pending'])
        saved = self.state.read_bytes()
        self.assertIn('incomplete rotated source row', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)
        # Replacing the already observed successor is ambiguous, even if the old inode remains.
        self.source.rename(self.root / 'unconsumed-intermediate')
        self.append(wire(BLOCKED))
        self.assertIn('continuity', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)

    def test_copy_truncate_and_regrowth_refused(self):
        self.append(wire(FAULT), wire(ATTACHED) * 3)
        self.initialize()
        self.cli('ack', self.cli('wait')['pending'])
        saved = self.state.read_bytes()
        original = self.source.stat()
        self.archive.write_bytes(self.source.read_bytes())  # Copy, not a retained inode.
        self.source.write_bytes(wire(BLOCKED))
        self.assertEqual(self.source.stat().st_ino, original.st_ino)
        self.assertIn('continuity', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)
        self.append(wire(BLOCKED) * 20)
        self.assertGreater(self.source.stat().st_size, original.st_size)
        self.assertIn('continuity', self.cli('wait', ok=False))
        self.assertEqual(self.state.read_bytes(), saved)

    def test_malformed_source_blocks_later_alert_and_does_not_leak(self):
        self.append(wire(FAULT), b'{malformed private input}\n', wire(BLOCKED))
        self.initialize()
        self.cli('ack', self.cli('wait')['pending'])
        saved = self.state.read_bytes()
        error = self.cli('wait', ok=False)
        self.assertIn('malformed or unsupported source row', error)
        self.assertNotIn('private input', error)
        self.assertEqual(self.state.read_bytes(), saved)
        self.assertIsNone(self.cli('pending'))

    def test_page_and_line_scan_limits(self):
        self.append(wire(FAULT) * 17, b'x' * (16 * 1024))
        self.initialize()
        first = self.cli('wait')
        self.assertEqual(first['count'], 16)
        self.cli('ack', first['pending'])
        second = self.cli('wait')
        self.assertEqual(second['count'], 1)
        self.cli('ack', second['pending'])
        self.assertIn('oversized source row', self.cli('wait', ok=False))


if __name__ == '__main__':
    unittest.main()
