"""Offline throughput qualification against synthetic journals and retained artifact shapes."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import desk
import lifecycle
import native_dispatch
import throughput


START = 1_700_000_000
END = START + 300
BASE = 'a' * 40


def summary(*samples):
    return {'n': len(samples), 'p50': samples[0] if samples else None,
            'p90': samples[-1] if samples else None, 'max': samples[-1] if samples else None}


class StandbyThroughput(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        self.path = self.work / 'desk/state.sqlite3'
        self.path.parent.mkdir()
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(desk.SCHEMA)

    def grant(self, index, at, *, closed=None, recovered=False):
        token = str(UUID(int=index))
        gap = f'L-meta-{index}'
        receipt = {'gap': {'id': gap, 'level': 'solid'}, 'lease': {'id': token}}
        self.db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES (?,?,?,?,?)',
                        (token, gap, json.dumps(receipt), END + 1, closed))
        self.db.execute('INSERT INTO request(id,action,sent,floor,received,body,evidence,outcome) '
                        "VALUES (?,'next',?,?,?,?,?,?)",
                        (f'next-{index}', at - 2, at - 2, None if recovered else at,
                         None if recovered else json.dumps(receipt),
                         json.dumps({'observed_at': at, 'body': receipt}) if recovered else None, f'grant {gap}'))
        return token

    def lead(self, token, name, *, phase, base=BASE, revision=0, candidate=None, ready=None, pr=None):
        run = self.work / 'runs' / name
        self.db.execute('INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,submitted_at,ready,pr) '
                        'VALUES (?,?,?,?,?,?,?,?,?)',
                        (token, token.encode(), str(run), base, phase, revision, candidate,
                         json.dumps(ready) if ready is not None else None, pr))
        return run

    def native_receipt(self, token, run, phase, index):
        self.db.execute('INSERT INTO native_dispatch(lease,run,ref,attempt,session,phase,job,agent) '
                        'VALUES (?,?,?,?,?,?,?,?)',
                        (token, str(run), BASE, f'{index:032x}', 'fixture-session', phase,
                         f'fixture-job-{index}', f'fixture-agent-{index}'))

    @staticmethod
    def artifact(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_exact_evidence_and_unavailable_phases(self):
        self.db.execute(lifecycle.SCHEMA)
        self.db.execute(lifecycle.TIMING_SCHEMA)
        self.db.execute(native_dispatch._SCHEMA)
        published = self.grant(1, START + 10, closed='submitted')
        run = self.lead(published, 'native-run', phase='submitted', base='b' * 40, revision=2,
                        candidate=START + 100, ready={'validation': 'pinned-build',
                        'ready_at': datetime.fromtimestamp(START + 115.25, timezone.utc).isoformat()}, pr=1)
        self.native_receipt(published, run, 'dispatched', 1)
        self.db.execute('INSERT INTO dispatched VALUES (?,?)', (published, START + 30))
        self.db.executemany('INSERT INTO lead_timing VALUES (?,?,?,?,?)', [
            (published, 1, START + 51, START + 61, START + 70),
            (published, 2, START + 104, START + 117, START + 124),
        ])
        self.db.execute("INSERT INTO request(id,action,lease,sent,floor,received,outcome) "
                        "VALUES ('release','release',?,?,?,?,'released')",
                        (published, START + 130, START + 130, START + 132))
        self.artifact(run / 'prepare-timings.json', {'fetch': 2, 'fetch_batch_wait': 0.001, 'race': 1,
                      'checkout': 2, 'workspace': 'sparse', 'attach': 0.2, 'brief': 3.1, 'total': 8.5})
        stage = self.work / 'verify/lifecycle' / run.name
        self.artifact(stage / '1/attempt.old/check-timings.json', {'staging_s': 99, 'sandbox_s': 101})
        self.artifact(stage / '2/attempt.a/check-timings.json', {'staging_s': 2, 'sandbox_s': 5})
        self.artifact(stage / '2/attempt.b/check-timings.json', {'staging_s': 4, 'sandbox_s': 15})
        (stage / '2/attempt.c').mkdir()
        (stage / '2/attempt.c/check.log').write_text('Lake and guards are not separate monotonic clocks\n')
        (stage / '2/attempt.link').symlink_to(stage / '1/attempt.old', target_is_directory=True)

        manual = self.grant(2, START + 12)
        manual_run = self.lead(manual, 'manual-run', phase='pr_pending', revision=1,
                               candidate=START + 110, ready={'ready_at': 'invalid'}, pr=2)
        self.db.execute('INSERT INTO dispatched VALUES (?,?)', (manual, START + 26))
        self.artifact(manual_run / 'prepare-timings.json', {'total': True, 'workspace': 'full'})
        stale = self.grant(3, START + 20, recovered=True)
        stale_run = self.lead(stale, 'stale-run', phase='working')
        self.native_receipt(stale, stale_run, 'stale', 3)
        self.grant(4, END + 1)
        self.db.commit()

        result = throughput._report(self.path, START, END)
        self.assertEqual(result['grant_cohort']['grants'], 3)
        self.assertEqual(result['grant_cohort']['dispatch_acknowledged'], 2)
        self.assertEqual(result['grant_cohort']['pr_confirmed'], 1)
        self.assertEqual(result['rpc']['next'], {'sent': 4, 'with_receipt_s': summary(2, 2)})
        self.assertEqual(result['coverage'], {
            'prepared_run_bindings': 3, 'prepare_timing_records': 1,
            'native_receipts': 2, 'native_stale_receipts': 1, 'native_durable_task_timestamps': 0,
            'check_attempt_directories': 3, 'check_timing_records': 2,
        })
        phases = result['stage_s']
        for phase, samples in {
            'grant_to_dispatch': (14, 20), 'grant_to_first_durable_task_proxy': (20,),
            'grant_to_dispatch_outside_timed_prepare': (11.5,), 'prepare_total': (8.5,),
            'prepare_fetch': (2,), 'prepare_fetch_batch_wait': (0.001,), 'prepare_race': (1,),
            'candidate_queue': (4,), 'checker': (13,), 'candidate_to_ready': (15.25,),
            'ready_to_pr': (8.75,), 'pr_to_release_send': (6,), 'grant_to_release_send': (120,),
        }.items():
            self.assertEqual(phases[phase], summary(*samples), phase)
        self.assertEqual(result['prepare_stage_s_by_workspace']['sparse']['checkout'], summary(2))
        self.assertNotIn('full', result['prepare_stage_s_by_workspace'])
        self.assertEqual(result['check_attempt_stage_s'], {
            'staging': summary(2, 4), 'sandbox': summary(5, 15), 'build': summary(), 'kernel_replay': summary(),
        })

    def test_legacy_fixture_cli_has_no_implicit_evidence(self):
        token = self.grant(1, START + 10)
        self.db.execute('INSERT INTO dispatched VALUES (?,?)', (token, START + 16))
        self.db.commit()
        output = io.StringIO()
        with patch.object(throughput.time, 'time', return_value=END), redirect_stdout(output):
            throughput.main(['--work', str(self.work), '--hours', '0.1'])
        result = json.loads(output.getvalue())
        self.assertEqual(result['stage_s']['grant_to_dispatch'], summary(6))
        self.assertEqual(result['stage_s']['grant_to_first_durable_task_proxy'], summary())
        self.assertEqual(result['stage_s']['candidate_queue'], summary())
        self.assertEqual(result['stage_s']['ready_to_pr'], summary())
        self.assertTrue(all(count == 0 for count in result['coverage'].values()))
        self.assertTrue(all(statistic == summary() for statistic in result['check_attempt_stage_s'].values()))


if __name__ == '__main__':
    unittest.main()
