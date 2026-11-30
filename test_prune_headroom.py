from contextlib import closing, redirect_stdout
import errno
import io
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import prepare_grant
import prune_headroom as headroom
import prune_runs


class PruneHeadroom(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.path = self.work / headroom.STATE

    def observe(self, scope, *measurements):
        with patch.object(headroom, '_space', side_effect=measurements):
            observer = headroom.Observation(self.work, scope, 'entry')
            for _ in measurements[1:]:
                observer.sample('phase_exit')
            observer.record()

    def status_at(self, available, *, inodes=900, fs='one'):
        with patch.object(headroom, '_space', return_value=(fs, available, inodes, 100)):
            return headroom.status(self.work)

    def test_durable_low_and_largest_drop_survive_rising_availability(self):
        self.observe('pruner', ('one', 40, 900, 1))
        self.observe('pruner', ('one', 60, 900, 2))
        self.observe('prepare', ('one', 70, 900, 3), ('one', 55, 890, 4))
        self.observe('prepare', ('one', 90, 900, 5), ('one', 80, 880, 6))
        self.observe('check', ('one', 80, 900, 7), ('one', 30, 880, 8))
        result = self.status_at(100)
        prune, prep, check = (result['history'][scope] for scope in headroom.SCOPES)
        self.assertEqual(prune, {
            'samples': 2, 'comparisons': 0, 'last_sample_at': 2,
            'low_water': {'bytes': 40, 'stage': 'entry', 'observed_at': 1}, 'largest_net_drop': None,
        })
        self.assertEqual(prep['samples'], 4)
        self.assertEqual(prep['comparisons'], 2)
        self.assertEqual(prep['largest_net_drop'], {'bytes': 15, 'stage': 'phase_exit', 'observed_at': 4})
        self.assertEqual(check['low_water'], {'bytes': 30, 'stage': 'phase_exit', 'observed_at': 8})
        self.assertEqual(result['low_water'], check['low_water'])
        self.assertEqual(result['bytes_after_largest_observed_net_drop'], 50)
        self.assertEqual(result['advisory'], 'above_observed_drop_not_a_safety_margin')
        self.assertEqual(self.status_at(30)['bytes_after_largest_observed_net_drop'], -20)
        self.assertEqual(self.status_at(50)['advisory'], 'inspect_now_at_or_below_observed_drop')
        self.assertEqual(self.status_at(100, inodes=0)['advisory'], 'inspect_now_filesystem_exhausted')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_failed_baseline_and_different_filesystem_do_not_infer_a_drop(self):
        self.observe('prepare', OSError(errno.EIO, 'sampling failed'), ('one', 60, 900, 3), ('one', 50, 900, 4))
        self.observe('check', ('one', 90, 900, 5), ('two', 1, 200, 6))
        result = self.status_at(70)
        self.assertEqual(result['advisory'], 'drop_evidence_unknown')
        self.assertIsNone(result['bytes_after_largest_observed_net_drop'])
        self.assertIsNone(result['history']['pruner'])
        self.assertEqual(result['history']['prepare']['samples'], 2)
        self.assertEqual(result['history']['prepare']['comparisons'], 0)
        self.assertIsNone(result['history']['prepare']['largest_net_drop'])
        self.assertEqual(result['history']['check']['samples'], 1)
        self.assertIsNone(self.status_at(100, fs='two')['low_water'])
        self.observe('check', ('two', 100, 900, 7), ('two', 80, 900, 8))
        self.assertIsNone(self.status_at(80)['history']['check'])
        self.assertEqual(self.status_at(80, fs='two')['history']['check']['comparisons'], 1)

    def test_status_never_creates_or_mutates_state_or_calls_pruning(self):
        retained = self.work / 'retained'
        retained.write_bytes(b'preserve')
        output = io.StringIO()
        fs = SimpleNamespace(f_fsid=10, f_bavail=23, f_bfree=90, f_frsize=4096, f_files=100, f_favail=14)
        with (redirect_stdout(output), patch('sys.argv', ['prune_runs.py', 'status']),
              patch.object(prune_runs.desk, 'WORK', self.work), patch.object(headroom.os, 'statvfs', return_value=fs),
              patch.object(prune_runs, '_initialize') as initialize, patch.object(prune_runs, '_routine') as routine,
              patch.object(prune_runs, '_backlog_chunk') as backlog):
            prune_runs.main()
        initialize.assert_not_called()
        routine.assert_not_called()
        backlog.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual(result['current']['available_bytes'], 23 * 4096)
        self.assertEqual(result['current']['available_inodes'], 14)
        self.assertEqual(result['history'], dict.fromkeys(headroom.SCOPES))
        self.assertFalse(self.path.exists())
        self.assertEqual(retained.read_bytes(), b'preserve')
        with patch.object(headroom.os, 'statvfs', side_effect=OSError(errno.EIO, 'sampling failed')):
            self.assertEqual(headroom.status(self.work)['advisory'], 'availability_unknown')
        for i in range(12):
            for scope in headroom.SCOPES:
                self.observe(scope, ('one', 100 + i, 900, i))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM observations').fetchone(), (3,))
        mtime = self.path.stat().st_mtime_ns
        self.assertEqual(self.status_at(112)['current']['available_bytes'], 112)
        self.assertEqual(self.path.stat().st_mtime_ns, mtime)

    def test_locked_evidence_store_is_optional(self):
        self.observe('pruner', ('one', 50, 900, 1))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN EXCLUSIVE')
            self.observe('pruner', ('one', 5, 900, 2))
            projected = self.status_at(40)
            self.assertEqual(projected['current']['available_bytes'], 40)
            self.assertIsNone(projected['low_water'])
        self.assertEqual(self.status_at(40)['low_water']['bytes'], 50)

    def test_watch_runs_pruning_before_failing_to_store_observation(self):
        actions = []

        def failed_write(*args, **kwargs):
            actions.append('observation write')
            raise OSError(errno.ENOSPC, 'observation store full')

        with (redirect_stdout(io.StringIO()), patch.object(headroom, '_space', return_value=('one', 0, 500, 1)),
              patch.object(headroom, '_connect', side_effect=failed_write),
              patch.object(prune_runs, '_initialize', return_value=123),
              patch.object(prune_runs, '_routine', side_effect=lambda *args: actions.append('routine')) as routine,
              patch.object(prune_runs, '_backlog_chunk', side_effect=lambda *args: actions.append('backlog')),
              patch.object(prune_runs.time, 'sleep', side_effect=StopIteration)):
            with self.assertRaises(StopIteration):
                prune_runs._watch(self.work, 24, False)
        self.assertEqual(actions, ['routine', 'backlog', 'observation write'])
        self.assertEqual(routine.call_args.args[2:], (123, 24, False))

    def test_preparation_failure_still_samples_exact_phase_exit(self):
        with patch.object(headroom, '_space', side_effect=(('one', 20, 900, 1), ('one', 5, 900, 2))):
            observer = headroom.Observation(self.work, 'prepare', 'before_files')
            with (tempfile.TemporaryFile(dir=self.work) as receipt, patch.object(prepare_grant, '_guard_stop'),
                  patch.object(prepare_grant.subprocess, 'run', side_effect=OSError(errno.ENOSPC, 'fixture full'))):
                with self.assertRaises(OSError) as failed:
                    prepare_grant._prepare_files(self.work, self.work, 'a' * 40, receipt, None, (),
                                                 observation=observer)
            self.assertEqual(failed.exception.errno, errno.ENOSPC)
            observer.record()
        self.assertEqual(self.status_at(80)['history']['prepare']['largest_net_drop'],
                         {'bytes': 15, 'stage': 'race', 'observed_at': 2})


if __name__ == '__main__':
    unittest.main()
