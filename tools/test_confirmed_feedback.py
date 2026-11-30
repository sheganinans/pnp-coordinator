"""Offline fixtures for the native confirmed feedback observer."""
from hashlib import sha256
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import sqlite3
import tempfile
from types import ModuleType
from typing import Any
import unittest

# Set PYTHONPATH to the installed reviewed legacy read-only component.
import repair_inbox as inbox


detector = ModuleType('confirmed_feedback')
SourceFileLoader(detector.__name__, str(Path(__file__).with_name('confirmed-feedback.py'))).exec_module(detector)

PR = 7123
LEASE = 'a3b0912f-3626-4cbd-a2dc-ba57e6977da6'
GAP = 'L-test-proof'
PATH = 'lean/PEqualNP/Outside/L_test_proof.lean'
PIN, HEAD, BLOB = 'a' * 40, 'b' * 40, 'c' * 40
REPAIRED_HEAD, REPAIRED_BLOB = 'd' * 40, 'e' * 40
FROZEN, DIGEST = '/private/repair.lean', '4' * 64


class NativeFeedbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.work = root / 'work'
        self.work.mkdir()
        self.native = root / 'native.sqlite3'
        db = sqlite3.connect(self.native)
        self.addCleanup(db.close)
        self.db = db
        db.executescript('''
            CREATE TABLE intake_attempts(id INTEGER PRIMARY KEY, kind TEXT, reply_status INTEGER, reply_body TEXT);
            CREATE TABLE intake_leases(lease TEXT PRIMARY KEY, gap TEXT, take_attempt INTEGER UNIQUE);
            CREATE TABLE intake_publication(lease TEXT PRIMARY KEY, gap TEXT, pin TEXT, candidate_path TEXT,
                digest TEXT, binding TEXT, commit_sha TEXT, blob_sha TEXT, phase TEXT, pr_number INTEGER);
        ''')
        self.grant = dict(gap=dict(id=GAP, file=PATH, statement='PRIVATE NATIVE STATEMENT'),
                          lease=dict(id=LEASE, terms=dict(kind='prove')))
        db.execute('INSERT INTO intake_attempts VALUES (1,?,?,?)', ('take', 200, json.dumps(self.grant)))
        db.execute('INSERT INTO intake_leases VALUES (?,?,1)', (LEASE, GAP))
        db.execute('INSERT INTO intake_publication VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (LEASE, GAP, PIN, '/private/frozen.lean', '1' * 64, '2' * 64, HEAD, BLOB, 'confirmed', PR))
        db.commit()
        self.routes = []
        self.pr: dict[str, Any] = dict(
            number=PR, html_url=f'{inbox.WEB}/pull/{PR}', user=dict(login=inbox.publish.OWNER),
            head=dict(ref=f'{GAP}-{PIN[:16]}', sha=HEAD, repo=dict(full_name=inbox.publish.FORK)),
            base=dict(ref='main', repo=dict(full_name=inbox.publish.REPO)), state='open', merged=False,
            body=f'Lease: {LEASE}', changed_files=1)
        self.files = [dict(filename=PATH, status='added', sha=BLOB)]

    def api(self, route):
        self.routes.append(route)
        if route == f'pulls/{PR}':
            return self.pr
        if route == f'pulls/{PR}/files?per_page=2':
            return self.files
        if route in {pattern.format(pr=PR) + f'?per_page={inbox.FEEDBACK_PAGE}&page=1'
                     for _, pattern, _ in inbox.FEEDBACK_ROUTES}:
            return []
        self.fail(f'unexpected observer route: {route}')

    def scan(self, api=None):
        return detector.scan(self.native, self.work, api=self.api if api is None else api)

    def tracked(self):
        with inbox.open_inbox(self.work) as db:
            return db.execute('SELECT pr FROM feedback_pr').fetchall()

    def fingerprints(self):
        with inbox.open_inbox(self.work) as db:
            return {fingerprint for fingerprint, in db.execute(
                'SELECT fingerprint FROM gleam_feedback_binding WHERE pr=?', (PR,))}

    def add_repair(self, phase, head, blob, *, number=PR):
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS intake_repairs(
                id INTEGER PRIMARY KEY, pr INTEGER, phase TEXT, frozen TEXT, digest TEXT,
                new_head TEXT, new_blob TEXT)''')
            self.db.execute('INSERT INTO intake_repairs(pr,phase,frozen,digest,new_head,new_blob) VALUES (?,?,?,?,?,?)',
                            (number, phase, FROZEN, DIGEST, head, blob))

    def test_verified_enrollment_is_durable_and_native_is_unchanged(self):
        # Old native databases have no repair side table.
        initial = self.native.read_bytes()
        self.assertEqual(self.scan()['enrolled'], 1)
        self.assertEqual(self.tracked(), [(PR,)])
        self.assertEqual(self.routes[:3], [f'pulls/{PR}', f'pulls/{PR}/files?per_page=2', f'pulls/{PR}'])
        self.routes.clear()
        self.assertEqual(self.scan()['enrolled'], 0)
        self.assertEqual(self.routes, [])
        self.assertEqual(self.native.read_bytes(), initial)
        journal = inbox.inbox_path(self.work).read_bytes()
        for private in (b'PRIVATE NATIVE STATEMENT', LEASE.encode(), b'/private/frozen.lean'):
            self.assertNotIn(private, journal)

    def test_only_latest_confirmed_repair_gets_a_new_exact_receipt(self):
        self.assertEqual(self.scan()['enrolled'], 1)
        original = self.fingerprints()
        self.add_repair('confirmed', '6' * 40, '7' * 40)
        self.add_repair('confirmed', REPAIRED_HEAD, REPAIRED_BLOB)
        self.add_repair('push', '8' * 40, '9' * 40)
        self.add_repair('confirmed', 'f' * 40, '0' * 40, number=PR + 1)
        initial = self.native.read_bytes()
        self.assertEqual(self.scan()['unverified'], 1)  # Original head is now stale.
        self.pr['head']['sha'] = REPAIRED_HEAD
        self.assertEqual(self.scan()['unverified'], 1)  # Original blob is also stale.
        self.assertEqual(self.fingerprints(), original)
        self.files[0]['sha'] = REPAIRED_BLOB
        self.assertEqual(self.scan()['enrolled'], 1)
        effective = (1, LEASE, GAP, PIN, FROZEN, DIGEST, '2' * 64, REPAIRED_HEAD,
                     REPAIRED_BLOB, PR, json.dumps(self.grant))
        fingerprint = sha256(json.dumps(effective, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
        self.assertEqual(self.fingerprints(), original | {fingerprint})
        self.assertEqual(self.tracked(), [(PR,)])
        self.routes.clear()
        self.assertEqual(self.scan()['enrolled'], 0)
        self.assertEqual(self.routes, [])
        self.assertEqual(self.native.read_bytes(), initial)

    def test_unconfirmed_repair_head_never_enrolls(self):
        self.add_repair('push', REPAIRED_HEAD, REPAIRED_BLOB)
        self.pr['head']['sha'] = REPAIRED_HEAD
        self.files[0]['sha'] = REPAIRED_BLOB
        self.assertEqual(self.scan()['unverified'], 1)
        self.assertEqual(self.tracked(), [])
        self.assertFalse(self.fingerprints())
        self.assertEqual(self.routes, [f'pulls/{PR}'])
        self.pr['head']['sha'] = HEAD
        self.files[0]['sha'] = BLOB
        self.assertEqual(self.scan()['enrolled'], 1)  # Original publication remains authoritative.

    def test_only_exact_confirmed_take_grant_is_considered(self):
        changes = (
            ('intake_publication', 'phase', 'Confirmed', 'confirmed'),
            ('intake_attempts', 'kind', 'beat', 'take'),
            ('intake_attempts', 'reply_status', 201, 200),
            ('intake_leases', 'gap', 'L-other-proof', GAP),
        )
        for table, column, bad, good in changes:
            with self.subTest(column=column):
                sql = f'UPDATE {table} SET {column}=?'
                with self.db:
                    self.db.execute(sql, (bad,))
                self.assertEqual(self.scan()['considered'], 0)
                with self.db:
                    self.db.execute(sql, (good,))
        self.grant['gap']['file'] = 'wrong.lean'
        with self.db:
            self.db.execute('UPDATE intake_attempts SET reply_body=?', (json.dumps(self.grant),))
        self.assertEqual(self.scan()['unverified'], 1)
        self.assertEqual(self.routes, [])
        self.assertEqual(self.tracked(), [])

    def test_wrong_file_or_moving_repaired_head_never_enrolls(self):
        self.add_repair('confirmed', REPAIRED_HEAD, REPAIRED_BLOB)
        self.pr['head']['sha'] = REPAIRED_HEAD
        self.files[0]['sha'] = BLOB
        self.assertEqual(self.scan()['unverified'], 1)
        self.assertEqual(self.tracked(), [])
        self.files[0]['sha'] = REPAIRED_BLOB
        self.routes.clear()

        def changed(route):
            pr = self.api(route)
            if route == f'pulls/{PR}' and self.routes.count(route) == 2:
                return dict(self.pr, head=dict(self.pr['head'], sha='f' * 40))
            return pr

        self.assertEqual(self.scan(changed)['unverified'], 1)
        self.assertEqual(self.tracked(), [])
        self.assertEqual(self.scan()['enrolled'], 1)

    def test_malformed_closed_pr_never_enrolls(self):
        self.pr.update(state='closed', closed_at='not-a-timestamp')
        self.assertEqual(self.scan()['unverified'], 1)
        self.assertEqual(self.tracked(), [])

    def test_prior_tracking_without_exact_binding_does_not_bypass_verification(self):
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.execute('INSERT INTO feedback_pr(pr) VALUES (?)', (PR,))
        self.files[0]['status'] = 'modified'
        self.assertEqual(self.scan()['unverified'], 1)
        self.assertEqual(self.tracked(), [(PR,)])
        self.files[0]['status'] = 'added'
        self.assertEqual(self.scan()['enrolled'], 1)
        self.routes.clear()
        with self.db:
            self.db.execute('UPDATE intake_publication SET binding=?', ('3' * 64,))
        self.assertEqual(self.scan()['enrolled'], 1)
        self.assertTrue(self.routes)

    def test_durable_cursor_advances_past_withheld_batch(self):
        for i in range(2, inbox.FEEDBACK_BATCH + 2):
            lease = LEASE[:-4] + f'{i:04x}'
            self.db.execute('INSERT INTO intake_attempts VALUES (?,?,?,?)',
                            (i, 'take', 200, json.dumps(dict(self.grant, lease=dict(id=lease, terms=dict(kind='prove'))))))
            self.db.execute('INSERT INTO intake_leases VALUES (?,?,?)', (lease, GAP, i))
            self.db.execute('''INSERT INTO intake_publication
                SELECT ?,gap,pin,candidate_path,digest,binding,commit_sha,blob_sha,phase,?
                FROM intake_publication WHERE lease=?''', (lease, PR + i - 1, LEASE))
        self.db.commit()
        encountered = []

        def unavailable(route):
            encountered.append(route)
            raise inbox.ObservationError('fixture temporarily unavailable')

        first = self.scan(unavailable)
        self.assertEqual(first['unverified'], inbox.FEEDBACK_BATCH)
        self.assertTrue(first['more'])
        second = self.scan(unavailable)
        self.assertEqual(second['unverified'], 1)
        self.assertFalse(second['more'])
        self.assertEqual(encountered, [f'pulls/{PR + i}' for i in range(inbox.FEEDBACK_BATCH + 1)])
        self.assertEqual(self.tracked(), [])
