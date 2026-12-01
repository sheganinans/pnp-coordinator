from contextlib import closing
from hashlib import sha256
import importlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import slow_proof_alerts as alerts


GAP = 'L-a-12'
LEASE = 'private-lease-id'
SCOPE = 'lease-' + sha256(LEASE.encode()).hexdigest()
FP = '0' * 64
PIN = '3' * 40
RECEIVED = 1_000
PARKED = 5_000
LATER = 2_000_000
SOURCE = Path(__file__).resolve().parents[1] / 'src/proof_runtime'


def schema(module):
    return (SOURCE / f'{module}.gleam').read_text().split('const schema = "\n', 1)[1].split('\n"', 1)[0]


class StallAdvisories(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        generation = root / 'old'
        generation.mkdir()
        self.owner = root / 'intake.sqlite3'
        self.registry = root / 'handoff.sqlite3'
        self.worker = generation / 'runtime.sqlite3'
        self.state = root / 'alerts.sqlite3'
        self.marker = generation / 'managed-generation'
        self.marker.write_text(json.dumps(dict(version='managed-v1', generation='old', identity='1' * 32,
                                               router=str(root), router_identity='2' * 32)))
        (root / 'handoff-owner').write_text('2' * 32)
        runtime = (SOURCE / 'runtime.gleam').read_text()
        receipt = 'CREATE TABLE IF NOT EXISTS admission_receipts('
        receipt += runtime.split('"' + receipt, 1)[1].split('"', 1)[0] + ';'
        for path, ddl in (
            (self.owner, '\n'.join(schema(name) for name in ('intake_journal', 'intake_publish', 'intake_repair'))),
            (self.registry, schema('handoff')),
            (self.worker, schema('store') + '\n' + receipt),
        ):
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(ddl)
        self.sql(self.owner, 'INSERT INTO intake_control(singleton,version,turn_at) VALUES (1,1,0)')
        self.sql(self.owner, '''INSERT INTO intake_attempts
            (id,kind,another,sent,reply_status,reply_body,received,outcome) VALUES (1,'take',0,0,200,'{}',?,?)''',
            RECEIVED, json.dumps(['taken', LEASE, GAP, 0, 8_000_000]))
        self.sql(self.owner, '''INSERT INTO intake_leases(lease,gap,take_attempt,admitted,issued_at,expires_at)
            VALUES (?,?,1,1,0,8000000)''', LEASE, GAP)
        self.sql(self.registry, 'INSERT INTO handoff_registry VALUES (1,?)', '2' * 32)
        self.sql(self.registry, "INSERT INTO handoff_generations VALUES ('old',?,?),('new',?,?)",
                 str(generation), '1' * 32, str(root / 'new'), '4' * 32)
        self.sql(self.registry, "INSERT INTO handoff_current VALUES(1,'new')")
        self.sql(self.registry, "INSERT INTO handoff_grants VALUES (?,'old',?)", SCOPE, FP)
        self.sql(self.worker, "INSERT INTO scopes(id,kind,module) VALUES (?,'grant','PEqualNP.Outside.L_a_12')", SCOPE)
        self.sql(self.worker, 'INSERT INTO admission_receipts VALUES (?,?,?)', SCOPE, FP, '{"ok":true,"data":1}')
        self.sql(self.worker, "INSERT INTO proof_inputs VALUES (?,'{}')", PIN)
        self.sql(self.worker, 'INSERT INTO scope_inputs VALUES (?,?)', SCOPE, PIN)
        self.sql(self.worker, '''INSERT INTO agents(id,scope,parent,role,prompt,phase,since)
            VALUES (1,?,0,'lead','private proof','waiting',?)''', SCOPE, PARKED)

    def sql(self, path, statement, *params):
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute(statement, params).fetchall()

    def scan(self, now, safe=lambda: True):
        return alerts.scan_stalls(self.owner, self.registry, self.state, now, safe)

    def event(self, at, kind, detail, attempt=0):
        self.sql(self.worker, '''INSERT INTO events(scope,agent,at,kind,detail,attempt)
            VALUES (?,1,?,?,?,?)''', SCOPE, at, kind, detail, attempt)

    def attempt(self, number, lane, at, end_detail='private command output'):
        self.sql(self.worker, "INSERT INTO attempts VALUES (?,1,?,'finished',?,?)", number, lane, at, at + 1)
        self.event(at, 'started', lane, number)
        self.event(at + 1, 'finished', end_detail, number)

    def freeze(self, number, digest, at):
        self.sql(self.worker, "INSERT INTO attempts VALUES (?,1,'freeze','finished',?,?)", number, at, at + 1)
        self.event(at, 'started', 'freeze', number)
        self.event(at + 1, 'candidate_frozen', digest)
        self.event(at + 1, 'finished', 'candidate frozen', number)
        self.sql(self.worker, "INSERT INTO candidates VALUES (?,?,?,?,'rejected')", SCOPE, digest, 'Private.lean', number)

    def expect(self, at, text):
        messages, incomplete = self.scan(at)
        self.assertFalse(incomplete)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith(f'{GAP}: {text}'))
        self.assertTrue(messages[0].endswith('; advisory only'))
        for private in (LEASE, SCOPE, PIN, FP, 'a' * 64, 'b' * 64, 'private proof', 'private command'):
            self.assertNotIn(private, messages[0])

    def test_original_waiting_scope_and_child_stability_across_restart(self):
        self.sql(self.worker, '''INSERT INTO agents(id,scope,parent,role,prompt,phase,since)
            VALUES (2,?,1,'specialist','private proof','waiting',?)''', SCOPE, PARKED)
        self.assertEqual(self.scan(PARKED + alerts.WAIT_REVIEW_MS), ([], False))
        child_done = 400_000
        self.sql(self.worker, "UPDATE agents SET phase='done',since=? WHERE id=2", child_done)
        self.assertEqual(self.scan(child_done + alerts.WAIT_REVIEW_MS - 1), ([], False))
        self.expect(child_done + alerts.WAIT_REVIEW_MS, 'root waiting with no recorded active dependency')
        importlib.reload(alerts)
        self.assertEqual(self.scan(child_done + alerts.WAIT_REVIEW_MS + 1), ([], False))
        self.sql(self.worker, 'UPDATE agents SET since=800000 WHERE id=1')
        self.expect(1_100_000, 'root waiting with no recorded active dependency')

    def test_activity_never_resets_distinct_bytes_milestone_episode(self):
        self.sql(self.worker, "UPDATE agents SET phase='ready' WHERE id=1")
        self.attempt(1, 'model', 2_000)
        self.freeze(2, 'a' * 64, 5_000)
        first_due = 5_001 + alerts.MILESTONE_REVIEW_MS
        self.assertEqual(self.scan(first_due - 200), ([], False))  # Old traffic is not evidence of current traffic.
        self.attempt(3, 'cheap', first_due - 100)
        self.assertEqual(self.scan(first_due - 1), ([], False))
        self.attempt(4, 'freeze', first_due - 50, 'duplicate candidate')
        self.expect(first_due, 'recent model/tool traffic; no observed distinct durable candidate milestone')
        self.attempt(5, 'solver', first_due + 10)
        importlib.reload(alerts)
        self.assertEqual(self.scan(first_due + 20), ([], False))
        self.freeze(6, 'b' * 64, first_due + 100)
        self.assertEqual(self.scan(first_due + 150), ([], False))
        second_due = first_due + 101 + alerts.MILESTONE_REVIEW_MS
        self.attempt(7, 'model', second_due - 100)
        self.expect(second_due, 'recent model/tool traffic; no observed distinct durable candidate milestone')

    def test_checkpoint_without_distinct_value_history_is_incomplete(self):
        self.sql(self.worker, "UPDATE agents SET phase='ready' WHERE id=1")
        self.attempt(1, 'model', 2_000)
        self.attempt(2, 'cheap', LATER - 100)
        self.sql(self.worker, '''CREATE TABLE ordinary_proof_memory(
            scope TEXT PRIMARY KEY, lead INTEGER, settled_at INTEGER, checkpoint TEXT)''')
        self.sql(self.worker, 'INSERT INTO ordinary_proof_memory VALUES (?,1,NULL,?)', SCOPE, 'private checkpoint')
        self.attempt(3, 'control', LATER - 50, 'checkpoint stored')
        self.assertEqual(self.scan(LATER), ([], True))
        self.assertFalse(self.state.exists())

    def test_racing_new_candidate_cannot_announce_old_milestone(self):
        self.sql(self.worker, "UPDATE agents SET phase='ready' WHERE id=1")
        self.attempt(1, 'model', 2_000)
        self.attempt(2, 'cheap', LATER - 100)
        read = alerts._stall_worker
        observations = 0

        def freeze_after_read(*args):
            nonlocal observations
            result = read(*args)
            observations += 1
            if observations == 1:
                self.freeze(3, 'a' * 64, LATER - 50)
            return result

        with mock.patch.object(alerts, '_stall_worker', side_effect=freeze_after_read):
            self.assertEqual(self.scan(LATER), ([], True))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.scan(LATER), ([], False))

    def test_only_admitted_live_unfenced_scopes_without_proof_or_desk_dependencies(self):
        for path, block, clear in (
            (self.owner, 'UPDATE intake_leases SET admitted=0', 'UPDATE intake_leases SET admitted=1'),
            (self.owner, 'UPDATE intake_leases SET halted=1', 'UPDATE intake_leases SET halted=0'),
            (self.owner, 'UPDATE intake_leases SET expires_at=1000000', 'UPDATE intake_leases SET expires_at=8000000'),
            (self.owner, 'UPDATE intake_control SET stopped=1', 'UPDATE intake_control SET stopped=0'),
            (self.worker, "UPDATE scopes SET phase='resolved' WHERE kind='grant'", "UPDATE scopes SET phase='open' WHERE kind='grant'"),
            (self.worker, "UPDATE agents SET phase='ready',lane='build'", "UPDATE agents SET phase='waiting',lane='model'"),
            (self.worker, "UPDATE agents SET phase='running',lane='verify'", "UPDATE agents SET phase='waiting',lane='model'"),
            (self.owner, f"INSERT INTO intake_attempts(id,kind,lease,sent) VALUES (2,'beat','{LEASE}',10000)",
             'DELETE FROM intake_attempts WHERE id=2'),
            (self.owner, f"INSERT INTO intake_publication VALUES ('{LEASE}','{GAP}','','','','','','','push',NULL)",
             'DELETE FROM intake_publication'),
            (self.owner, f"INSERT INTO intake_repairs(pr,checker_run,old_head,old_blob,gap,lease,source,digest,phase) "
             f"VALUES (1,2,'x','x','{GAP}','{LEASE}','private','x','checking')", 'DELETE FROM intake_repairs'),
        ):
            with self.subTest(block=block):
                self.sql(path, block)
                self.assertEqual(self.scan(LATER), ([], False))
                self.assertFalse(self.state.exists())
                self.sql(path, clear)

    def test_incomplete_or_changed_evidence_never_consumes_an_episode(self):
        self.sql(self.worker, "UPDATE admission_receipts SET response='{\"ok\":true,\"data\":2}'")
        self.assertEqual(self.scan(LATER), ([], True))
        self.sql(self.worker, "UPDATE admission_receipts SET response='{\"ok\":true,\"data\":1}'")
        self.assertEqual(self.scan(LATER, mock.Mock(side_effect=[True, False])), ([], False))
        read = alerts._stall_worker

        def fence_after_read(*args):
            result = read(*args)
            self.sql(self.worker, "UPDATE scopes SET phase='resolved' WHERE kind='grant'")
            return result

        with mock.patch.object(alerts, '_stall_worker', side_effect=fence_after_read):
            self.assertEqual(self.scan(LATER), ([], True))
        self.sql(self.worker, "UPDATE scopes SET phase='open' WHERE kind='grant'")
        routes = alerts._routes(self.registry, [SCOPE])
        with mock.patch.object(alerts, '_routes', side_effect=[routes, (routes[0], {SCOPE: None})]):
            self.assertEqual(self.scan(LATER), ([], True))
        self.assertFalse(self.state.exists())
        self.expect(LATER, 'root waiting with no recorded active dependency')
