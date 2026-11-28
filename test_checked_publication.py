"""Exercise checked-proof salvage with the real private journal and no remote writes."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import checked_publication as checked
import desk
import lifecycle
import lifecycle_publish as publish
import test_lifecycle_publish as fixture


NOW = 1_790_000_000.0


class HaltSchedule(BaseException):
    pass


class CheckedPublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.run_path = self.work / 'runs' / 'exact'
        (self.run_path / 'scratch').mkdir(parents=True)
        self.auth = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff='offline fixture')
        auth = self.work / 'authority.json'
        auth.write_text(json.dumps(self.auth))
        auth.chmod(0o600)
        data = fixture.candidate()
        receipt = json.loads(data['receipt'])
        receipt['lease']['expires_at'] = '2030-01-01T00:00:00Z'
        with desk.writer(self.work) as db, db:
            desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, json.dumps(receipt).encode()),
                             NOW, self.auth, NOW)
            db.execute('UPDATE intake SET armed=1')
        token = lifecycle.issue(self.work, fixture.GAP, fixture.LEASE, self.run_path, fixture.PIN, now=NOW)
        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, fixture.GAP, NOW, run=str(self.run_path))
        (self.run_path / 'scratch' / 'candidate.lean').write_bytes(data['source'])
        lifecycle.submit(self.work, token, 'candidate.lean', data['source_sha'], now=NOW)
        lifecycle.transition(self.work, lifecycle.jobs(self.work, NOW)[0], 'checking', now=NOW)
        lifecycle.transition(self.work, lifecycle.jobs(self.work, NOW)[0], 'ready', now=NOW,
                             ready=fixture.readiness())

    def release(self):
        with desk.writer(self.work) as db:
            args = argparse.Namespace(command='release', gap=fixture.GAP, reason='other', program=None)
            desk.dispatch(db, args, self.auth, lambda: NOW, lambda *_: desk.Reply(200, None,
                json.dumps({'released': fixture.GAP, 'reason': 'other'}).encode()))

    def test_proof_of_uses_checked_artifact_and_existing_scheduler(self):
        self.release()
        calls = []
        reacquired = json.loads(fixture.candidate()['receipt'])
        token = '00000000-0000-0000-0000-000000000043'
        reacquired['lease'].update(id=token, expires_at='2030-01-01T00:00:00Z')

        def transport(action, params):
            calls.append((action, params))
            return desk.Reply(200, None, json.dumps(reacquired).encode())

        with redirect_stdout(io.StringIO()):
            self.assertEqual(desk.main(['next', '--proof-of', fixture.GAP], work=self.work,
                                       clock=lambda: NOW + 5, transport=transport), 0)
            self.assertEqual(calls, [])
            with self.assertRaises(HaltSchedule):
                desk.main(['schedule'], work=self.work, clock=lambda: NOW + 5, transport=transport,
                          sleep=lambda _: (_ for _ in ()).throw(HaltSchedule()))
        self.assertEqual(calls, [('next', {'handle': desk.HANDLE, 'gap': fixture.GAP, 'have': 'proof', 'value': '1'})])
        self.assertIsNone(desk.status(self.work, NOW + 5)['intake_target'])
        frozen, basename = checked.reusable_candidate(self.work, token, reacquired)
        self.assertEqual((frozen['source'], basename), (fixture.SOURCE, Path(fixture.PATH).name))
        reacquired['gap']['statement'] = 'False'
        self.assertIsNone(checked.reusable_candidate(self.work, token, reacquired))

    def test_ambiguous_pr_is_read_back_without_replaying_or_renewing(self):
        with self.assertRaisesRegex(ValueError, 'no live lease'):
            checked.queue(self.work, self.run_path, 1, NOW)
        self.release()
        self.assertEqual(checked.queue(self.work, self.run_path, 1, NOW), 'queued')
        backend = Mock(spec=publish)
        backend.make_commit.return_value = fixture.COMMIT
        backend.find_push.return_value = True
        backend.find_pr.side_effect = [None, None, 17]
        backend.create_pr.side_effect = publish.PublishError('uncertain write')
        times = (NOW, NOW + 1, NOW + 61, NOW + 121)
        with patch.object(desk.upstream, 'step_state', return_value='open'), redirect_stdout(io.StringIO()):
            for stamp in times:
                task = checked.next_job(self.work, stamp, armed=True)
                self.assertIsNotNone(task)
                checked.process(self.work, task, clock=lambda: stamp, backend=backend)
        row, = checked.inventory(self.work)
        self.assertEqual((row['phase'], row['pr'], row['commit_sha']), ('submitted', 17, fixture.COMMIT))
        backend.push.assert_called_once()
        backend.create_pr.assert_called_once()
        self.assertTrue(backend.create_pr.call_args.args[1]['unleased'])
        self.assertEqual(desk.status(self.work, times[-1])['queued_releases'], [])
