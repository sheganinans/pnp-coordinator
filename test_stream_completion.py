"""Offline tests over the real ledger and publication binding; no remote reads or writes."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import brief
import desk
import lifecycle
import lifecycle_publish as publisher
import prepare_grant

NOW = 1_700_000_000
BASE = 'a' * 40
GAP = 'L-fixture-42'
BASENAME = 'L_fixture_42.lean'
ASSIGNMENT = {'id': GAP, 'file': 'lean/PEqualNP/Outside/' + BASENAME,
              'module': 'PEqualNP.Outside.L_fixture_42', 'statement': 'True', 'imports': []}
CANDIDATE = b'theorem PEqualNP.Outside.L_fixture_42 : True := trivial\n'


class StreamCompletion(TestCase):
    def setUp(self):
        parent = desk.WORK / 'verify'
        parent.mkdir(parents=True, exist_ok=True)
        temp = TemporaryDirectory(dir=parent)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.auth = dict(handle=desk.HANDLE, retired=[], not_before=0, handoff='offline stream fixture')
        auth_file = self.work / 'authority.json'
        auth_file.write_text(json.dumps(self.auth))
        auth_file.chmod(0o600)
        stop = patch.object(desk, '_guard_stop')
        stop.start()
        self.addCleanup(stop.stop)

    def admit(self, number, kind, *, shard=False, reductions=False):
        token = str(UUID(int=number))
        receipt = {'gap': ASSIGNMENT | {'kind': kind}, 'lease': {
            'id': token, 'expires_at': datetime.fromtimestamp(NOW + 300, timezone.utc).isoformat()}}
        if shard:
            receipt['gap']['shard_spec'] = 'Fixture enumerates range indices starting at zero.'
            receipt.update(shard=0, shards=2)
        if reductions:
            receipt['gap']['reductions'] = True
        raw = json.dumps(receipt).encode()
        with desk.writer(self.work) as db, db:
            self.assertEqual(desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, raw), NOW,
                                              self.auth, NOW), ('grant ' + GAP, 0))
        return token, raw

    def prepare(self, token, *, cut=False, search=False):
        def files(work, run, ref, receipt, evidence, notes, *, observation, cut=False, search=False):
            (run / 'scratch').mkdir()
            parsed, _ = brief._receipt_fields(json.loads(receipt.read()))
            self.assertEqual(parsed['kind'], 'check')
            if cut:
                self.assertIs(parsed['reductions'], True)
            else:
                self.assertEqual(parsed['search_assignment']['shard'], 0)
            self.prepared_as_cut = cut
            self.prepared_as_search = search
            return BASE, False

        with patch.object(prepare_grant, '_prepare_files', side_effect=files):
            result = prepare_grant.prepare(GAP, BASE, None, work=self.work, clock=lambda: NOW)
        self.assertEqual(self.prepared_as_cut, cut)
        self.assertEqual(self.prepared_as_search, search)
        run = Path(result['run'])
        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, GAP, NOW, run=str(run))
        return run, lifecycle.mount_token(self.work, run)

    def test_search_witness_freezes_exact_canonical_bytes_under_existing_runner(self):
        token, raw = self.admit(1, 'search', shard=True)
        with patch.object(desk.upstream, '_fetch_refute_row', return_value=json.dumps({'gaps': [ASSIGNMENT]}).encode()):
            run, capability = self.prepare(token, search=True)
        digest = sha256(CANDIDATE).hexdigest()
        (run / 'scratch' / BASENAME).write_bytes(CANDIDATE)
        with self.assertRaisesRegex(desk.DeskError, 'canonical'):
            lifecycle.submit(self.work, capability, 'other.lean', digest, now=NOW)
        with self.assertRaisesRegex(desk.DeskError, 'bytes do not match'):
            lifecycle.submit(self.work, capability, BASENAME, 'b' * 64, now=NOW)
        with self.assertRaisesRegex(desk.DeskError, 'unresolved'):
            lifecycle.finish(self.work, capability, 'exhausted', digest, now=NOW)
        submitted = lifecycle.submit(self.work, capability, BASENAME, digest, now=NOW)
        self.assertEqual((submitted['phase'], submitted['revision']), ('queued', 1))
        (run / 'scratch' / BASENAME).write_text('mutated after freeze')
        job, = lifecycle.jobs(self.work, now=NOW)
        self.assertEqual(job['source'], CANDIDATE)
        self.assertEqual(job['receipt'], raw)
        self.assertEqual(publisher._gap(job), ASSIGNMENT | {'kind': 'check'})
        with self.assertRaisesRegex(publisher.PublishError, 'missing its exact binding'):
            publisher._gap({key: value for key, value in job.items() if key != 'stream'})
        with self.assertRaisesRegex(publisher.PublishError, 'invalid exact search witness binding'):
            publisher._gap(job | {'receipt': raw + b' '})

    def test_conflicting_search_row_does_not_create_a_dispatch_binding(self):
        token, _ = self.admit(1, 'search', shard=True)
        row = ASSIGNMENT | {'statement': 'False'}
        with patch.object(desk.upstream, '_fetch_refute_row', return_value=json.dumps({'gaps': [row]}).encode()):
            with self.assertRaises(prepare_grant.PreparationFault):
                self.prepare(token, search=True)
        self.assertEqual(lifecycle.inventory(self.work, now=NOW), [])
        with self.assertRaisesRegex(brief.BriefError, 'incomplete'):
            brief._receipt_fields({'gap': ASSIGNMENT | {'kind': 'search'}, 'lease': {'id': token}})

    def test_incidental_shard_keeps_its_existing_route_without_a_new_row_request(self):
        token, _ = self.admit(1, 'prove', shard=True)
        with patch.object(desk.upstream, '_fetch_refute_row',
                          side_effect=AssertionError('legacy preparation must not fetch a stream row')):
            run, capability = self.prepare(token)
        (run / 'scratch' / BASENAME).write_bytes(CANDIDATE)
        with self.assertRaisesRegex(desk.DeskError, 'exact prepared shard binding'):
            lifecycle.submit(self.work, capability, BASENAME, sha256(CANDIDATE).hexdigest(), now=NOW)
        status = lifecycle.finish(self.work, capability, 'other', 'fixture closed the exact shard', now=NOW)
        self.assertEqual(status['phase'], 'release')

    def test_cut_prepares_a_manual_handoff_and_cannot_submit_as_parent(self):
        token, _ = self.admit(1, 'cut', reductions=True)
        row = ASSIGNMENT | {'reductions': True}
        with patch('cut_grant._fetch_refute_row', return_value=json.dumps({'gaps': [row]}).encode()):
            run, capability = self.prepare(token, cut=True)
        (run / 'scratch' / BASENAME).write_bytes(CANDIDATE)
        with self.assertRaisesRegex(desk.DeskError, 'manual reduction handoff'):
            lifecycle.submit(self.work, capability, BASENAME, sha256(CANDIDATE).hexdigest(), now=NOW)
        with self.assertRaisesRegex(desk.DeskError, 'unresolved'):
            lifecycle.finish(self.work, capability, 'reduced', 'not a confirmed cut', now=NOW)
        self.assertEqual(lifecycle.inspect(self.work, capability, now=NOW)['phase'], 'working')
        self.assertEqual(lifecycle.jobs(self.work, now=NOW), [])
