"""Deterministic offline model checks for exact-generation independence."""
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import product
import json
import unittest

import desk
import test_desk as fixture


@dataclass(frozen=True)
class Effect:
    name: str
    action: str
    status: int | None
    body: bytes | None
    independent: bool
    mode: str = 'ordinary'
    quarantined: bool = False
    received: bool = True


WORKER_1101 = b'error code: 1101\n'
UNAVAILABLE = b'Service unavailable\n'
# Consumer contract, not the production classification predicate. A completed
# HTTP exchange can allow independent work without settling the remote effect.
CAPTURED_503 = (
    Effect('beat captured 503', 'beat', 503, UNAVAILABLE, True),
    Effect('release captured 503', 'release', 503, UNAVAILABLE, True),
)
EFFECTS = CAPTURED_503 + (
    Effect('beat captured 1101', 'beat', 500, WORKER_1101, True),
    Effect('release captured 1101', 'release', 500, WORKER_1101, True),
    Effect('beat no reply', 'beat', None, None, True),
    Effect('release no reply', 'release', None, None, True),
    Effect('beat 503 incomplete body', 'beat', 503, None, False),
    Effect('release 503 incomplete body', 'release', 503, None, False),
    Effect('beat 503 missing receive time', 'beat', 503, UNAVAILABLE, False, received=False),
    Effect('release 503 missing receive time', 'release', 503, UNAVAILABLE, False, received=False),
    Effect('beat completed text server error', 'beat', 500, b'unrecognized', True),
    Effect('ordinary next captured 503', 'next', 503, b'{"error":"unavailable"}', True),
    Effect('ordinary next other server error', 'next', 502, UNAVAILABLE, True),
    Effect('ordinary next fragment', 'next', 503, b'{"lea', False),
    Effect('ordinary next nested partial grant', 'next', 503, b'{"result":{"lease":{}}}', False),
    Effect('ordinary next inconsistent duplicate identity', 'next', 503, b'{"gap":{},"gap":null}', False),
    Effect('ordinary next authorization failure', 'next', 403, b'{"error":"forbidden"}', False),
    Effect('ordinary next success carrying a possible grant', 'next', 200, b'{"gap":{}}', False),
    Effect('ordinary next no reply', 'next', None, None, False),
    Effect('ordinary next ended and isolated', 'next', None, None, True, quarantined=True),
    Effect('hard next captured 503', 'next', 503, UNAVAILABLE, False, mode='hard'),
    Effect('named next no reply', 'next', None, None, False, mode='named'),
)
A, B = 'L-meta-1', 'L-meta-2'
REQUEST = '1' * 24


@contextmanager
def desk_case():
    case = fixture.DeskCommands()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def recorded(case, request):
    with desk._journal(desk._desk_directory(case.work)) as db:
        row = db.execute('SELECT lease,action,gap,sent,received,status,body,outcome FROM request WHERE id=?',
                         (request,)).fetchone()
        return tuple(row)


def holdings(case):
    with desk._journal(desk._desk_directory(case.work)) as db:
        return {r['id']: (r['gap'], r['expiry'], r['closed']) for r in db.execute('SELECT * FROM lease')}


def seed(case, effect, slots):
    # Only A can be at a time boundary. The next-control has no affected lease
    # and cannot accidentally be blocked by another lease expiring.
    expires = case.now
    with desk.writer(case.work) as db, db:
        for index in range(1, slots + 1):
            receipt = fixture.receipt(index)
            ended = effect.action != 'next' and index == 1
            db.execute('INSERT INTO lease(id,gap,expiry,beat,receipt) VALUES (?,?,?,?,?)',
                       (receipt['lease']['id'], receipt['gap']['id'], expires if ended else expires + 1800,
                        expires - 110, json.dumps(receipt)))
        lease, gap = (fixture.receipt(1)['lease']['id'], A) if effect.action != 'next' else (
            None, A if effect.mode == 'named' else None)
        db.execute('''INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,body)
                      VALUES (?,?,?,?,?,?,?,?,?,?)''',
                   (REQUEST, effect.action, gap, lease, 'other' if effect.action == 'release' else None,
                    expires - 100, expires - 100,
                    expires - 99 if effect.received and effect.status is not None else None,
                    effect.status, effect.body))
        if effect.action == 'next':
            db.execute('INSERT INTO request_intake VALUES (?,?)', (REQUEST, effect.mode))
        if effect.quarantined:
            db.execute('INSERT INTO intake_quarantine VALUES (?,?)', (REQUEST, expires - 30))


def set_gate(case, gate):
    with desk.writer(case.work) as db, db:
        db.execute('DELETE FROM intake_drain')
        db.execute('DELETE FROM upstream_stop')
        db.execute('UPDATE intake SET armed=?', (int(gate != 'disarmed'),))
        if gate == 'drained':
            db.execute('INSERT INTO intake_drain VALUES(1)')
        if gate == 'stop':
            desk._latch_stop(db, '1' * 40)


class SchedulerIndependence(unittest.TestCase):
    def test_pending_effect_isolation_matrix(self):
        for effect, slots in product(EFFECTS, (2, desk.CAPACITY)):
            with desk_case() as case:
                seed(case, effect, slots)
                original = recorded(case, REQUEST)
                original_holdings = holdings(case)
                for gate in ('armed', 'disarmed', 'drained', 'stop'):
                    set_gate(case, gate)
                    for offset in (-1, 0, 1):
                        with self.subTest(effect=effect.name, slots=slots, gate=gate, expiry_offset=offset):
                            now = case.now + offset
                            state = desk.status(case.work, now, _read_ref=False)
                            plan = desk._schedule_plan(state, now)
                            uncharged = effect.independent and (effect.action == 'release' or (
                                effect.action == 'beat' and offset >= 0))
                            allowed = gate == 'armed' and effect.independent and slots - int(uncharged) < desk.CAPACITY
                            action = plan.action
                            self.assertEqual(action.command if action else None, 'next' if allowed else None)
                            if gate == 'armed' and not effect.independent:
                                self.assertEqual(plan.blocker, 'pending_request')
                            if allowed:
                                self.assertFalse(action.hard)
                                self.assertIsNone(getattr(action, 'unit', None))
                            self.assertEqual([row['id'] for row in state['pending']], [REQUEST])
                self.assertEqual(recorded(case, REQUEST), original)
                self.assertEqual(holdings(case), original_holdings)

    def test_other_generation_can_renew_and_release_without_replaying_pending(self):
        for effect in EFFECTS:
            with self.subTest(effect=effect.name), desk_case() as case:
                seed(case, effect, 2)
                original = recorded(case, REQUEST)
                old = fixture.receipt(1)['lease']['id']
                old_holding = holdings(case)[old]
                if effect.action != 'next':
                    case.cmd('beat', A, code=2)
                    case.cmd('release', A, 'other', code=2)
                case.cmd('beat', B, response=fixture.reply({'lease': fixture.receipt(2)['lease']}))
                # Release is permitted during STOP; an unresolved A effect must
                # not be mistaken for a request against B.
                set_gate(case, 'stop')
                case.cmd('release', B, 'other', response=fixture.reply({'released': B, 'reason': 'other'}))
                self.assertEqual([item[0] for item in case.calls], ['beat', 'release'])
                self.assertEqual(recorded(case, REQUEST), original)
                self.assertEqual(holdings(case)[old], old_holding)
                self.assertEqual(holdings(case)[fixture.receipt(2)['lease']['id']][2], 'other')

    def test_captured_503_reoffer_then_late_exact_reconciliation(self):
        for effect in CAPTURED_503:
            with self.subTest(effect=effect.name), desk_case() as case:
                seed(case, effect, 2)
                old = fixture.receipt(1)['lease']['id']
                new = fixture.receipt(201)['lease']
                fresh = fixture.receipt(1) | {'lease': new}
                # A queued exact target cannot leak through its own pending effect.
                with desk.writer(case.work) as db, db:
                    db.execute('INSERT INTO intake_target VALUES(1,?)', (A,))
                original = recorded(case, REQUEST)
                parameters = {'handle': desk.HANDLE, 'another': '1'}
                case.run_schedule(jumps=[], requests=[(case.now, 'next', parameters, fixture.reply(fresh))])
                self.assertEqual(case.calls, [('next', parameters)])
                self.assertEqual(recorded(case, REQUEST), original)
                after = holdings(case)
                self.assertEqual(after[old][2], 'superseded')
                self.assertEqual((after[new['id']][0], after[new['id']][2]), (A, None))
                item, = case.status()['pending']
                reply_body = ({'lease': fixture.receipt(1)['lease']} if effect.action == 'beat' else
                              {'released': A, 'reason': 'other'})
                wrong = case.evidence(item, lease=new['id'], status=200, body=reply_body)
                case.cmd('recover', REQUEST, '--evidence', wrong, code=2)
                self.assertEqual(recorded(case, REQUEST), original)
                self.assertEqual(holdings(case), after)
                exact = case.evidence(item, lease=old, status=200, body=reply_body)
                case.cmd('recover', REQUEST, '--evidence', exact, code=int(effect.action == 'beat'))
                settled = recorded(case, REQUEST)
                self.assertEqual(settled[:-1], original[:-1])
                self.assertEqual(settled[-1], 'superseded_renewal' if effect.action == 'beat' else 'released')
                self.assertEqual(case.status()['pending'], [])
                self.assertEqual(holdings(case)[old], (
                    A, after[old][1], 'superseded' if effect.action == 'beat' else 'other'))
                self.assertEqual(holdings(case)[new['id']], after[new['id']])
                self.assertEqual(holdings(case)[fixture.receipt(2)['lease']['id']],
                                 after[fixture.receipt(2)['lease']['id']])
                self.assertEqual(case.calls, [('next', parameters)])


if __name__ == '__main__':
    unittest.main()
