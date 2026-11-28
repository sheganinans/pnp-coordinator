"""Exercise draft isolation and the exact editorial commit boundary."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import frontier
from frontier_catalog import ACCEPTED_REF
import frontier_dependency_review as review
import frontier_review_editor as editor
import frontier_sources as sources

PROOF = 'lean/PEqualNP/Outside/L_editor_fixture.lean'


class ReviewEditor(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.archive = self.root / 'archive'
        self.collection = self.archive / 'collection'
        self.collection.mkdir(parents=True)
        self.mailbox = self.root / 'mailbox'
        self.outbox = self.mailbox / 'ops'
        self.outbox.mkdir(parents=True)
        self.lead = self.root / 'lead-patches'
        self.lead.mkdir()
        with frontier.journal(self.archive, write=True):
            pass
        store = self.archive / 'main.git'
        sources._prepare_store(store)
        git = lambda *args, **options: sources._git(store, *args, **options).strip().decode()
        blob = git('hash-object', '-w', '--stdin', stdin=b'theorem L_editor_fixture : True := by trivial\n')
        parts = PROOF.split('/')
        tree = git('mktree', stdin=f'100644 blob {blob}\t{parts[-1]}\n'.encode())
        for directory in reversed(parts[:-1]):
            tree = git('mktree', stdin=f'040000 tree {tree}\t{directory}\n'.encode())
        self.pin = git('-c', 'user.name=Editor Fixture', '-c', 'user.email=fixture@example.invalid', 'commit-tree', tree,
                       stdin=b'public fixture\n')
        git('update-ref', ACCEPTED_REF, self.pin)
        self.anchor = f'{self.pin}:{PROOF}@{blob}'
        self.replies = {}
        boundary = patch.object(editor, '_mail', side_effect=self.mail)
        boundary.start()
        self.addCleanup(boundary.stop)

    def mail(self, root, action, key, *args):
        self.assertEqual(root, self.mailbox)
        if action == 'read':
            return self.replies[key]
        self.assertEqual(action, 'send')
        kind, summary, _, ref, _, next_action = args
        path = self.outbox / f'{key}.json'
        path.write_bytes(editor._body(dict(id=key, sender='ops', kind=kind, summary=summary, ref=ref, action=next_action)))
        return {'sent': key}

    def stage(self, lens, mode='recurring', decision='Use this exact projection before increasing the size budget.'):
        scope = review.load_scope(editor.SCOPES / f'frontier-{lens}-scope.json')
        evidence = review.encode([{'id': self.anchor, 'role': 'new', 'lines': [1, 1]}])
        proof = review.encode({'model': review.MODEL, 'fallback_observed': False, 'tool_calls_observed': 0,
                               'completed_assistant_messages': 1, 'stop_reason': 'stop'})
        result = review.encode({'batch': 'editor-fixture', 'action': 'triage', 'evidence_ids': [self.anchor],
                                'missing_bridge': 'Check whether the projection preserves the gate basis.',
                                'priority_or_decision': {'name': 'Projection first', 'change': decision}})
        with review.state_db(self.archive / f'{lens}-review', self.collection, scope, write=True) as db:
            assert db is not None
            with db:
                db.execute('INSERT INTO attempt(mode,before_pin,at_pin,batch,evidence,paths,status,started,finished,result,model) '
                           "VALUES (?,?,?,?,?,?,'triage',1,2,?,?)",
                           (mode, '1' * 40, self.pin, 'editor-fixture', evidence, review.encode([PROOF]), result, proof))

    def approve(self, reply, keys, *, anchor=None, action='record-frontier-note'):
        path = self.lead / f'{reply}.json'
        raw = editor._body({'title': 'A checked projection premise', 'text': 'First verify preservation of the exact gate basis.',
                            'basis': keys, 'sources': [anchor or self.anchor], 'replaces': None})
        path.write_bytes(raw)
        self.replies[reply] = {'id': reply, 'kind': 'decision', 'sender': 'lead', 'action': action,
                               'reply_to': keys[0], 'ref': f'sha256:{editor._digest(raw)}'}

    def notes(self):
        with frontier.journal(self.archive) as db:
            return frontier.notes(db, '', None, 10)['notes']

    def test_only_recurring_candidates_are_delivered_and_never_write_notes(self):
        self.stage('dependency')
        self.stage('methods', mode='frozen:control')
        self.assertEqual(editor.deliver(self.archive, self.mailbox, dry=True),
                         {'candidates': 1, 'already_sent': 0, 'sent': []})
        key, = editor.deliver(self.archive, self.mailbox)['sent']
        self.assertEqual(editor.deliver(self.archive, self.mailbox),
                         {'candidates': 1, 'already_sent': 1, 'sent': []})
        evidence = self.outbox / '.frontier-proposals' / f'{key}.json'
        self.assertEqual(review.decode(evidence.read_bytes())['evidence'][0]['id'], self.anchor)
        self.assertEqual(self.notes(), [])

    def test_one_approved_synthesis_can_combine_lenses_and_retry_exactly(self):
        self.stage('dependency')
        self.stage('methods')
        keys = editor.deliver(self.archive, self.mailbox)['sent']
        self.assertEqual(len(keys), 2)
        reply = 'lead-frontier-note-projection'
        self.approve(reply, keys)
        note, existing = editor.publish(self.archive, self.mailbox, self.lead, reply)
        self.assertFalse(existing)
        self.assertEqual(editor.publish(self.archive, self.mailbox, self.lead, reply), (note, True))
        self.assertEqual([n['id'] for n in self.notes()], [note])
        other = 'lead-frontier-note-duplicate'
        self.approve(other, keys[:1])
        with self.assertRaisesRegex(editor.EditorialError, 'already been incorporated'):
            editor.publish(self.archive, self.mailbox, self.lead, other)

    def test_unapproved_wrong_digest_and_unrelated_blob_cannot_reach_shared_notes(self):
        self.stage('dependency')
        keys = editor.deliver(self.archive, self.mailbox)['sent']
        reply = 'lead-frontier-note-denied'
        self.approve(reply, keys, action='none')
        with self.assertRaisesRegex(editor.EditorialError, 'explicit Lead note approval'):
            editor.publish(self.archive, self.mailbox, self.lead, reply)
        self.approve(reply, keys)
        (self.lead / f'{reply}.json').write_text('different bytes')
        with self.assertRaisesRegex(editor.EditorialError, 'digest does not match'):
            editor.publish(self.archive, self.mailbox, self.lead, reply)
        self.approve(reply, keys, anchor=f'{self.pin}:{PROOF}@' + '2' * 40)
        with self.assertRaisesRegex(editor.EditorialError, 'exact delivered proposals'):
            editor.publish(self.archive, self.mailbox, self.lead, reply)
        self.assertEqual(self.notes(), [])


if __name__ == '__main__':
    unittest.main()
