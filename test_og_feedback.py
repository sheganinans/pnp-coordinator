from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import tempfile
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import patch

from og_runtime.client import OgClient, OgResult
from og_runtime.feedback import FeedbackFollower, feedback_events, feedback_snapshot
from og_runtime.supervisor import Journal


_NOW = 1_800_000_000.0
_OLD = _NOW - 7200


def _id(number):
    return f'{number:064x}'


@dataclass(frozen=True)
class _HandIn:
    number: int
    agent: str = 'proof-0001'
    generation: str = _id(1000)
    kind: str = 'proof'

    @property
    def admission(self):
        return f'{self.number:032x}'

    @property
    def task(self):
        return _id(self.number)

    @property
    def receipt(self):
        return _id(self.number + 100)

    @property
    def bytes(self):
        return _id(self.number + 200)

    def native_receipt(self, **changes):
        return {'id': self.receipt, 'task': self.task, 'kind': self.kind,
                'bytes': self.bytes, 'at': int(_OLD * 1000), **changes}

    def status_entry(self, stage='accepted', *, row_task=None, **receipt_changes):
        return {'task': self.task if row_task is None else row_task, 'cause': 'pnp',
                'until': int((_OLD + 30) * 1000), 'ended': 'dropped',
                'hand_ins': [{'receipt': self.native_receipt(**receipt_changes), 'stage': stage}]}


class HistoricalFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'runtime'
        self.og_home = self.root.parent / 'synthetic-og-home'
        self.og_home.mkdir()
        self.now = _NOW
        self.enterContext(patch.object(time, 'time', lambda: self.now))
        self.owner = Journal(self.root)
        self.addCleanup(self.owner.db.close)
        native = self.enterContext(patch.object(OgClient, 'run', side_effect=AssertionError('native invocation')))
        self.addCleanup(native.assert_not_called)

    def _result(self, *, recent=(), takes=(), failure=None):
        active = [{k: v for k, v in entry.items() if k != 'ended'} for entry in takes]
        payload = None if failure else {'ok': True, 'verb': 'status', 'account': {'account': 'fixture'},
                                        'takes': active, 'recent': list(recent)}
        return OgResult(returncode=None if failure else 0, payload=payload,
                        stdout_path=self.root / 'unused.stdout', stderr_path=self.root / 'unused.stderr',
                        stdout_preview='', stderr_preview='', failure=failure,
                        mutation_possible=False, uncertain=False)

    def _save(self, hand, row, kind, *, at, **evidence):
        event = {k: row[k] for k in ('admission', 'generation', 'task', 'state', 'until', 'admitted',
                                      'submitted', 'receipt', 'receipt_kind') if k in row}
        with patch.object(time, 'time', return_value=at):
            self.owner.save(hand.agent, row, kind, event | evidence)
        return row

    def _row(self, hand):
        return {'admission': hand.admission, 'task': hand.task, 'generation': hand.generation,
                'state': 'running', 'admitted': _OLD - 20, 'until': int((_OLD + 30) * 1000),
                'lease_status': 'held', 'lease_epoch': 1, 'pending': {}, 'unresolved': {}}

    def _submit(self, hand):
        split = hand.kind == 'split'
        row = self._row(hand) | {'state': 'submitted', 'receipt': hand.receipt, 'stage': 'queued',
                                 'submitted': _OLD, 'judge_bytes': None if split else hand.bytes}
        if split:
            row['receipt_kind'] = 'split'
        args = ['add', hand.task, '--split', 'fixture.json'] if split else ['submit', hand.task, 'fixture.lean']
        payload = {'ok': True, 'verb': args[0], 'cause': 'pnp', 'task': hand.task,
                   'stage': 'queued', 'receipt': hand.native_receipt()}
        return self._save(hand, row, 'split-handed-in' if split else 'handed-in', at=_OLD,
                          returncode=0, failure=None, uncertain=False, payload=payload,
                          operation={'args': args, 'task': hand.task, 'judge_bytes': hand.bytes,
                                     'candidate_sha256': hand.bytes, 'started_ms': int((_OLD - 1) * 1000)})

    def _close(self, hand, row, *, at=_OLD + 1):
        return self._save(hand, row | {'state': 'closed', 'closed': at, 'lease_status': 'gone',
                                       'lease_gone': True, 'lease_epoch': row['lease_epoch'] + 1},
                          'admission-closed', at=at)

    def _status_event(self, hand, row, *, recent=(), takes=(), at):
        return self._save(hand, row | {'last_status': at}, 'status-result', at=at,
                          returncode=0, failure=None, uncertain=False,
                          payload=self._result(recent=recent, takes=takes).payload)

    @contextmanager
    def _collecting(self, *, result=None, status=None, parallel=4):
        follower = FeedbackFollower(self.root, self.og_home, poll_seconds=300, parallel=parallel)
        try:
            with patch.object(follower, '_status', return_value=result or self._result(), side_effect=status) as mock:
                yield follower, mock
        finally:
            follower.close()

    def _receipts(self):
        return feedback_snapshot(self.root)['receipts']

    def _events(self, kind, *, after=0):
        return [event for event in feedback_events(self.root, after=after) if event['kind'] == kind]

    def _owner_records(self):
        db = self.owner.db
        return (self.owner.rows(),
                db.execute('SELECT admission,agent,data FROM admissions ORDER BY admission').fetchall(),
                db.execute('SELECT seq,at,agent,kind,data FROM events ORDER BY seq').fetchall())

    def test_closed_admission_gets_terminal_feedback_without_changing_owner(self):
        hand = _HandIn(1)
        submitted = self._submit(hand)
        submitted = self._status_event(hand, submitted, recent=[hand.status_entry('queued')], at=self.now - 1)
        with self._collecting() as (follower, status):
            follower.poll()
            self.assertEqual(self._receipts()[hand.receipt]['stage'], 'queued')
            self.assertEqual(self._events('verdict'), [])
            status.assert_not_called()

            self._close(hand, submitted, at=self.now)
            owner_before = self._owner_records()
            self.now += 60
            status.return_value = self._result(recent=[hand.status_entry()])
            follower.poll()
            status.assert_called_once_with(hand.agent, hand.generation)

        receipt = self._receipts()[hand.receipt]
        self.assertEqual({k: receipt[k] for k in ('task', 'agent', 'admission', 'generation', 'kind', 'bytes', 'stage')},
                         {'task': hand.task, 'agent': hand.agent, 'admission': hand.admission,
                          'generation': hand.generation, 'kind': 'proof', 'bytes': hand.bytes, 'stage': 'accepted'})
        self.assertEqual(len(self._events('verdict')), 1)
        self.assertEqual(self._owner_records(), owner_before)

        self.now += 60
        with self._collecting() as (follower, status):
            follower.poll()
            status.assert_not_called()
        self.assertEqual(len(self._events('verdict')), 1)

    def test_reused_alias_routes_owner_status_to_exact_old_receipt(self):
        old = _HandIn(1)
        new = _HandIn(2, generation=_id(1001))
        foreign = _HandIn(3)
        self._close(old, self._submit(old))
        new_row = self._submit(new)
        status_at = self.now - 1
        self._status_event(new, new_row, at=status_at, takes=[new.status_entry('queued')],
                           recent=[old.status_entry(), foreign.status_entry()])
        owner_before = self._owner_records()

        with self._collecting() as (follower, status):
            follower.poll()
            status.assert_not_called()

        receipts = self._receipts()
        self.assertEqual(set(receipts), {old.receipt, new.receipt})
        self.assertEqual((receipts[old.receipt]['task'], receipts[old.receipt]['admission'],
                          receipts[old.receipt]['generation'], receipts[old.receipt]['stage']),
                         (old.task, old.admission, old.generation, 'accepted'))
        self.assertEqual((receipts[new.receipt]['task'], receipts[new.receipt]['stage']), (new.task, 'queued'))
        verdict, = self._events('verdict')
        self.assertEqual((verdict['data']['receipt'], verdict['data']['task'], verdict['data']['admission']),
                         (old.receipt, old.task, old.admission))
        self.assertEqual(self._owner_records(), owner_before)

    def test_journal_replay_and_restart_deduplicate_and_keep_original_time(self):
        hand = _HandIn(1)
        submitted = self._submit(hand)
        observed_at = _OLD + 10
        payload = [hand.status_entry()]
        self._status_event(hand, submitted, recent=payload, at=observed_at)
        self._status_event(hand, submitted, takes=payload, at=observed_at + 1)

        with self._collecting() as (follower, status):
            follower.poll()
            follower.poll()
            status.assert_not_called()
        verdict, = self._events('verdict')
        self.assertEqual(verdict['at'], observed_at)
        receipt = self._receipts()[hand.receipt]
        self.assertEqual(receipt['first_observed_accepted_at'], observed_at)
        self.assertGreaterEqual(receipt['observed'], observed_at)
        self.assertLessEqual(receipt['observed'], observed_at + 1)

        self.now += 3600
        self._status_event(hand, submitted, recent=payload, at=self.now - 1)
        with self._collecting() as (follower, status):
            follower.poll()
            status.assert_not_called()

        self.assertEqual(self._events('verdict'), [verdict])
        self.assertEqual(self._events('verdict', after=verdict['seq']), [])
        self.assertEqual(self._receipts()[hand.receipt]['first_observed_accepted_at'], observed_at)

    def test_missing_receipt_remains_pending_and_attempt_is_durable(self):
        hand = _HandIn(1)
        self._close(hand, self._submit(hand))
        owner_before = self._owner_records()
        unlinked = _id(999)
        result = self._result(recent=[hand.status_entry(id=unlinked)])
        with self._collecting(result=result) as (follower, status):
            follower.poll()
            follower.poll()
            status.assert_called_once_with(hand.agent, hand.generation)
        with self._collecting(result=result) as (follower, status):
            follower.poll()
            status.assert_not_called()
        receipts = self._receipts()
        pending = receipts[hand.receipt]
        self.assertEqual((pending['task'], pending['admission'], pending['kind'], pending['bytes'], pending['stage']),
                         (hand.task, hand.admission, hand.kind, hand.bytes, 'queued'))
        self.assertIsNone(pending['first_observed_accepted_at'])
        self.assertEqual(receipts[unlinked]['stage'], 'accepted')
        self.assertEqual(receipts[unlinked]['task'], hand.task)
        self.assertIsNone(receipts[unlinked]['admission'])
        verdict, = self._events('verdict')
        self.assertEqual(verdict['data']['receipt'], unlinked)
        self.assertIsNone(verdict['data']['admission'])
        self.assertEqual(self._owner_records(), owner_before)

    def test_fallback_groups_stale_pending_aliases_and_bounds_concurrency(self):
        old = _HandIn(1)
        same_alias = _HandIn(2)
        other = _HandIn(3, agent='proof-0002')
        third = _HandIn(4, agent='proof-0003')
        fresh = _HandIn(5, agent='proof-0004')
        terminal = _HandIn(6, agent='proof-0005')
        no_hand = _HandIn(7, agent='proof-0006')
        for hand in (old, same_alias, other, third):
            self._close(hand, self._submit(hand))
        self._status_event(fresh, self._submit(fresh), recent=[fresh.status_entry('queued')], at=self.now - 1)
        self._status_event(terminal, self._submit(terminal), recent=[terminal.status_entry('rejected')], at=_OLD + 1)
        self._save(no_hand, self._row(no_hand), 'admission-result', at=_OLD)
        owner_before = self._owner_records()
        entries = {old.agent: [old.status_entry(), same_alias.status_entry()],
                   other.agent: [other.status_entry()], third.agent: [third.status_entry()]}
        lock, two_running, release = Lock(), Event(), Event()
        active = peak = 0

        def read_status(agent, _generation):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    two_running.set()
            try:
                if not release.wait(5):
                    raise AssertionError('parallel status calls did not reach the gate')
                return self._result(recent=entries[agent])
            finally:
                with lock:
                    active -= 1

        def open_gate():
            two_running.wait(5)
            release.set()

        with self._collecting(status=read_status, parallel=2) as (follower, status):
            gate = Thread(target=open_gate)
            gate.start()
            try:
                follower.poll()
            finally:
                release.set()
                gate.join()
            self.assertCountEqual([call.args for call in status.call_args_list],
                                  [(hand.agent, hand.generation) for hand in (old, other, third)])
            self.assertTrue(two_running.is_set())
            self.assertEqual(peak, 2)

        receipts = self._receipts()
        self.assertEqual({receipt for receipt, data in receipts.items() if data['stage'] == 'accepted'},
                         {hand.receipt for hand in (old, same_alias, other, third)})
        self.assertEqual(receipts[fresh.receipt]['stage'], 'queued')
        self.assertEqual(receipts[terminal.receipt]['stage'], 'rejected')
        self.assertEqual(self._owner_records(), owner_before)

    def test_failed_status_is_visible_and_later_success_recovers(self):
        hand = _HandIn(1)
        self._close(hand, self._submit(hand))
        owner_before = self._owner_records()
        with self._collecting(result=self._result(failure='timeout')) as (follower, status):
            follower.poll()
            follower.poll()
            status.assert_called_once_with(hand.agent, hand.generation)
        error, = self._events('feedback-error')
        self.assertEqual((error['data']['agent'], error['data']['failure']), (hand.agent, 'timeout'))
        self.assertEqual(self._receipts()[hand.receipt]['stage'], 'queued')
        self.assertEqual(self._events('verdict'), [])
        self.assertEqual(self._events('feedback-recovered'), [])

        self.now += 60
        with self._collecting(result=self._result(recent=[hand.status_entry()])) as (follower, status):
            follower.poll()
            follower.poll()
            status.assert_called_once_with(hand.agent, hand.generation)
        recovered, = self._events('feedback-recovered', after=error['seq'])
        self.assertEqual(recovered['data']['agent'], hand.agent)
        self.assertEqual(len(self._events('verdict', after=error['seq'])), 1)
        self.assertEqual(self._receipts()[hand.receipt]['stage'], 'accepted')
        self.assertEqual(self._owner_records(), owner_before)

    def test_conflicting_task_kind_and_bytes_do_not_accept_known_receipts(self):
        wrong_task, wrong_nested_task, wrong_kind, wrong_bytes = (_HandIn(i) for i in range(1, 5))
        handins = (wrong_task, wrong_nested_task, wrong_kind, wrong_bytes)
        for hand in handins:
            self._close(hand, self._submit(hand))
        # Keep the right receipt ID while changing one identity component at a time.
        result = self._result(recent=[
            wrong_task.status_entry(row_task=_id(900), task=_id(900)),
            wrong_nested_task.status_entry(task=_id(901)),
            wrong_kind.status_entry(kind='split'),
            wrong_bytes.status_entry(bytes=_id(902)),
        ])
        with self._collecting(result=result) as (follower, status):
            follower.poll()
            status.assert_called_once_with(wrong_task.agent, wrong_task.generation)

        receipts = self._receipts()
        for hand in handins:
            with self.subTest(task=hand.task):
                receipt = receipts[hand.receipt]
                self.assertEqual((receipt['task'], receipt['kind'], receipt['bytes'], receipt['stage']),
                                 (hand.task, 'proof', hand.bytes, 'queued'))
                self.assertIsNone(receipt['first_observed_accepted_at'])
        self.assertEqual(self._events('verdict'), [])
        conflicts = {receipt for event in self._events('feedback-error')
                     if event['data']['failure'] == 'receipt-identity-mismatch'
                     for receipt in event['data']['receipts']}
        self.assertEqual(conflicts, {hand.receipt for hand in handins})

    def test_same_receipt_conflict_in_owner_payload_cannot_win_by_order(self):
        hand = _HandIn(1)
        row = self._submit(hand)
        self._status_event(hand, row, takes=[hand.status_entry()],
                           recent=[hand.status_entry(bytes=_id(900))], at=self.now - 1)
        with self._collecting() as (follower, status):
            follower.poll()
            status.assert_not_called()
        receipt = self._receipts()[hand.receipt]
        self.assertEqual(receipt['stage'], 'queued')
        self.assertIsNone(receipt['first_observed_accepted_at'])
        self.assertEqual(self._events('verdict'), [])
        conflict, = self._events('feedback-error')
        self.assertEqual(conflict['data']['failure'], 'receipt-identity-mismatch')
        self.assertEqual(conflict['data']['receipts'], [hand.receipt])

    def test_accepted_split_retains_split_kind(self):
        split = _HandIn(1, kind='split')
        self._close(split, self._submit(split))
        with self._collecting(result=self._result(recent=[split.status_entry()])) as (follower, status):
            follower.poll()
            status.assert_called_once_with(split.agent, split.generation)
        receipt = self._receipts()[split.receipt]
        self.assertEqual((receipt['kind'], receipt['stage'], receipt['bytes']), ('split', 'accepted', split.bytes))
        verdict, = self._events('verdict')
        self.assertEqual((verdict['data']['receipt'], verdict['data']['kind']), (split.receipt, 'split'))


if __name__ == '__main__':
    unittest.main()
