from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import slow_proof_alerts as alerts


GAP = 'L-meta-100'
LEASE = 'synthetic-grant-receipt'
SCOPE = 'lease-' + sha256(LEASE.encode()).hexdigest()
DIGEST = 'd' * 64
PIN = 'f' * 40
FP = '0' * 64


class SlowProofAlerts(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.owner, self.registry, self.worker = (root / p for p in ('intake.sqlite3', 'handoff.sqlite3', 'runtime.sqlite3'))
        self.state = root / 'alerts.sqlite3'
        self.marker = root / 'managed-generation'
        self.marker.write_text(json.dumps(dict(version='managed-v1', generation='g1', identity='1' * 32,
                                               router=str(root), router_identity='2' * 32)))
        (root / 'handoff-owner').write_text('2' * 32)
        schemas = {
            self.owner: '''CREATE TABLE intake_control(singleton,version,stopped);
                INSERT INTO intake_control VALUES (1,1,0);
                CREATE TABLE intake_attempts(id,kind,lease,received,reply_status,outcome,sent);
                CREATE TABLE intake_leases(lease,gap,take_attempt,admitted,expires_at,release_reason,terminal,halted,closed);
                CREATE TABLE intake_publication(lease,phase,digest,pin,pr_number);''',
            self.registry: '''PRAGMA application_id=1347309640;
                PRAGMA user_version=1;
                CREATE TABLE handoff_registry(singleton,identity);
                CREATE TABLE handoff_generations(generation,state,identity);
                CREATE TABLE handoff_grants(grant,generation,admission_sha256);''',
            self.worker: '''CREATE TABLE scopes(id,kind,phase,module);
                CREATE TABLE admission_receipts(grant_id,fingerprint,response);
                CREATE TABLE scope_inputs(scope,pin);
                CREATE TABLE agents(id,scope,role,parent,phase,lane);
                CREATE TABLE attempts(id,agent,lane,started,phase,ended);
                CREATE TABLE events(seq INTEGER PRIMARY KEY,scope,agent,at,kind,detail,attempt);
                CREATE TABLE candidates(scope,digest,attempt,state);''',
        }
        for path, sql in schemas.items():
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(sql)
        self.sql(self.owner, 'INSERT INTO intake_attempts VALUES (1,\'take\',NULL,1000,200,?,0)',
                 json.dumps(['taken', LEASE, GAP, 0, 900_000]))
        self.sql(self.owner, 'INSERT INTO intake_leases VALUES (?,?,1,0,900000,NULL,0,0,0)', LEASE, GAP)
        self.sql(self.registry, 'INSERT INTO handoff_registry VALUES (1,?)', '2' * 32)
        self.sql(self.registry, 'INSERT INTO handoff_generations VALUES (\'g1\',?,?)', str(root), '1' * 32)

    def sql(self, path, statement, *params):
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute(statement, params).fetchall()

    def route(self, *, admit=True):
        self.sql(self.registry, 'INSERT INTO handoff_grants VALUES (?,\'g1\',?)', SCOPE, FP)
        if not admit:
            return
        self.sql(self.owner, 'UPDATE intake_leases SET admitted=1')
        self.sql(self.worker, "INSERT INTO scopes VALUES (?,'grant','open','PEqualNP.Outside.L_meta_100')", SCOPE)
        self.sql(self.worker, 'INSERT INTO admission_receipts VALUES (?,?,?)', SCOPE, FP, '{"ok":true,"data":1}')
        self.sql(self.worker, 'INSERT INTO scope_inputs VALUES (?,?)', SCOPE, PIN)
        self.sql(self.worker, "INSERT INTO agents VALUES (1,?,'lead',0,'ready','model')", SCOPE)

    def event(self, at, kind, detail, attempt=0, agent=1):
        self.sql(self.worker, 'INSERT INTO events VALUES (NULL,?,?,?,?,?,?)', SCOPE, agent, at, kind, detail, attempt)

    def attempt(self, n, lane, at, *, phase='running', until=None, agent=1):
        self.sql(self.worker, 'INSERT INTO attempts VALUES (?,?,?,?,?,?)', n, agent, lane, at, phase, until)
        self.event(at, 'started', lane, n, agent)

    def scan(self, at, *, safe=lambda: True):
        return alerts.scan(self.owner, self.registry, self.state, at, safe)

    def expect(self, at, label):
        messages, incomplete = self.scan(at)
        self.assertFalse(incomplete)
        self.assertEqual(len(messages), 1)
        self.assertIn(label, messages[0])
        self.assertNotIn(LEASE, messages[0])

    def test_grant_first_claim_threshold_and_restart(self):
        self.assertEqual(self.scan(60_999), ([], False))
        self.expect(61_000, 'no durable root model claim (60s elapsed)')
        self.route()
        self.assertEqual(self.scan(62_000), ([], False))  # Same durable episode after routing and reopen.
        self.attempt(1, 'model', 65_000)
        self.assertEqual(self.scan(180_000), ([], False))

    def test_on_time_claim_and_insufficient_worker_evidence(self):
        self.route()
        self.attempt(1, 'model', 20_000)
        self.assertEqual(self.scan(80_000), ([], False))
        self.marker.unlink()
        self.assertEqual(self.scan(81_000), ([], True))

    def test_verify_queue_exact_attempt_and_checked_local_closeout(self):
        self.route()
        self.attempt(1, 'model', 2_000, phase='finished', until=4_000)
        self.attempt(2, 'freeze', 5_000, phase='finished', until=6_000)
        self.event(6_000, 'candidate_frozen', DIGEST)
        self.event(6_000, 'finished', 'candidate frozen', 2)
        self.sql(self.worker, "INSERT INTO candidates VALUES (?,?,2,'queued')", SCOPE, DIGEST)
        self.sql(self.worker, "UPDATE agents SET lane='verify'")
        self.assertEqual(self.scan(65_999), ([], False))
        self.expect(66_000, 'verify queued (60s elapsed)')
        self.sql(self.worker, "UPDATE agents SET phase='running'")
        self.attempt(3, 'verify', 67_000, agent=2)
        self.assertEqual(self.scan(547_000), ([], True))
        self.attempt(4, 'verify', 68_000)
        self.assertEqual(self.scan(547_999), ([], False))
        self.expect(548_000, 'verify claimed; build vs kernel unknown')
        self.assertEqual(self.scan(548_100), ([], False))
        self.sql(self.worker, "UPDATE attempts SET phase='finished',ended=549000 WHERE id=4")
        self.sql(self.worker, "UPDATE candidates SET state='kernel_checked'")
        self.event(549_000, 'candidate_kernel_checked', DIGEST)
        self.event(549_000, 'message', 'from 0')
        self.event(549_000, 'finished', 'kernel_checked', 3)
        self.assertEqual(self.scan(610_000), ([], True))
        self.sql(self.worker, "UPDATE events SET attempt=4 WHERE kind='finished' AND detail='kernel_checked'")
        self.expect(610_000, 'kernel checked; local publication not yet reserved')
        self.sql(self.owner, "INSERT INTO intake_publication VALUES (?,'pull',?,?,NULL)", LEASE, DIGEST, PIN)
        self.assertEqual(self.scan(611_000), ([], False))
        self.expect(671_000, 'local publication awaiting confirmation (pull) (60s since first observed)')
        self.sql(self.owner, "UPDATE intake_publication SET phase='confirmed',pr_number=100")
        self.sql(self.owner, "UPDATE intake_leases SET release_reason='submitted',terminal=1,closed=1,halted=1")
        self.assertEqual(self.scan(820_000), ([], False))  # Waiting on upstream review is not a local stall.

    def test_finished_release_unknown_and_safety_boundaries(self):
        self.route()
        self.attempt(1, 'model', 2_000, phase='finished', until=4_000)
        self.attempt(2, 'control', 5_000, phase='finished', until=6_000)
        self.sql(self.worker, "UPDATE agents SET phase='done'")
        self.event(6_000, 'agent_done', 'lead')
        self.event(6_000, 'finished', 'done', 2)
        self.expect(66_000, 'lead finished; local release not yet recorded')
        self.sql(self.owner, "UPDATE intake_leases SET release_reason='missing_lemma'")
        self.sql(self.owner, "INSERT INTO intake_attempts VALUES (3,'release',?,NULL,NULL,NULL,67000)", LEASE)
        self.assertEqual(self.scan(127_000, safe=mock.Mock(side_effect=[True, False])), ([], False))
        self.expect(127_000, 'local release outcome unknown (60s elapsed)')
        self.assertEqual(self.scan(128_000), ([], False))
        self.sql(self.owner, "UPDATE intake_attempts SET id=4,sent=129000 WHERE id=3")
        self.sql(self.owner, 'UPDATE intake_control SET stopped=1')
        self.assertEqual(self.scan(189_000), ([], False))
        self.sql(self.owner, 'UPDATE intake_control SET stopped=0')
        self.expect(189_000, 'local release outcome unknown (60s elapsed)')
        self.assertEqual(self.scan(900_000), ([], False))

    def test_registry_rotation_during_read_cannot_emit_or_consume_episode(self):
        self.route(admit=False)
        read_routes = alerts._routes
        original = read_routes(self.registry, [SCOPE])
        with mock.patch.object(alerts, '_routes', side_effect=[original, ('changed', {})]):
            with self.assertRaisesRegex(ValueError, 'binding changed'):
                self.scan(61_000)
        self.expect(61_000, 'no durable root model claim')
