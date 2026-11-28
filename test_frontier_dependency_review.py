"""Exercise pinned dependency triage with pure source and model event fixtures."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import frontier_dependency_review as review
import frontier_sources as sources


OLD, NEXT, LATEST = '1' * 40, '2' * 40, '3' * 40
ALPHA, BETA, GAMMA, DELTA, EPSILON, ZETA = (
    sources.OUTSIDE + f'L_dependency_{i}.lean' for i in range(1, 7))
NOTE = 'notes/reviewed-dependency.md'
A, B, C = 'a' * 40, 'b' * 40, 'c' * 40


def model_events(payload, *, provider='openai-codex', model='gpt-6.2-sol', extra=(), stop='stop'):
    return ('\n'.join(json.dumps(event) for event in (*extra, {
        'type': 'message_end', 'message': {'role': 'assistant', 'provider': provider, 'model': model,
                                          'stopReason': stop, 'content': [{'type': 'text',
                                                                            'text': json.dumps(payload)}]}
    })) + '\n').encode()


def no_action(capsule):
    return model_events({'batch': capsule['batch'], 'action': 'no_action'})


def finding(capsule, refs):
    return {'batch': capsule['batch'], 'action': 'triage', 'evidence_ids': refs,
            'missing_bridge': 'Show the two labelled residual maps are identical.',
            'priority_or_decision': {'name': 'residual-to-posted transfer', 'change': 'Prioritize identity over framing.'}}


class FixtureArchive:
    def __init__(self):
        self.tip = OLD
        self.snapshots = {OLD: {}, NEXT: {}, LATEST: {}}

    def latest(self):
        return self.tip

    def verify_span(self, before, at, latest):
        order = {OLD: 0, NEXT: 1, LATEST: 2}
        if (latest != self.tip or any(pin not in order for pin in (before, at, latest))
                or not order[before] <= order[at] <= order[latest]):
            raise review.ReviewFence('fixture requires ordered accepted snapshots')

    def inventory(self, pin, scope):
        return {p: blob for p, blob in self.snapshots[pin].items() if scope.includes(p) or p in scope.anchors}

    def excerpt(self, path, _blob):
        raw = (b'# Reviewed public context\n\nThe residual is labelled.\n' if path == NOTE else
               f'theorem PEqualNP.Outside.{Path(path).stem} : True := by trivial\n'.encode())
        return review.statement_excerpt(path, raw)


class DependencyReplay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / 'review'
        self.source = self.root / 'collection'
        self.archive = FixtureArchive()
        self.scope = review.Scope('labelled residual', 'Does this change the named transfer priority?',
                                  (sources.OUTSIDE,), (NOTE,))
        self.model = Mock(side_effect=no_action)

    def tick(self, **kwargs):
        with review.writer_lock(self.state) as locked:
            self.assertTrue(locked)
            with review.state_db(self.state, self.source, self.scope, write=True) as db:
                return review.review_tick(db, self.archive, self.scope, execute=self.model, **kwargs)

    def status(self, replay=None):
        with review.state_db(self.state, self.source, self.scope) as db:
            return review.status(db, self.scope, replay)

    def test_restart_baseline_and_unrelated_or_context_only_changes_do_not_launch(self):
        self.assertIsNone(self.status()['checkpoint'])
        self.assertFalse(self.state.exists())
        self.archive.snapshots[OLD] = {ALPHA: A, NOTE: A}
        self.archive.snapshots[NEXT] = {ALPHA: A, NOTE: C, 'README.md': B}
        self.assertIsNone(self.tick())
        self.assertEqual(self.status()['checkpoint'], OLD)
        self.assertIsNone(self.tick())
        self.archive.tip = NEXT
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick())
        self.model.assert_not_called()
        self.assertEqual(self.status()['checkpoint'], NEXT)
        self.assertEqual(self.status()['attempts'], [])

    def test_frozen_replay_uses_exact_surviving_new_superseded_deleted_and_note_evidence(self):
        self.archive.snapshots[OLD] = {ALPHA: A, BETA: B, GAMMA: A, NOTE: C}
        self.archive.snapshots[NEXT] = {BETA: B, GAMMA: C, DELTA: A, NOTE: C}
        self.archive.snapshots[LATEST] = {ALPHA: C, EPSILON: C, NOTE: B}
        self.archive.tip = LATEST
        self.tick(initialize=OLD)
        self.model.assert_not_called()

        def answer(capsule):
            refs = {entry['role']: entry['id'] for entry in capsule['evidence']}
            self.assertEqual(refs, {'surviving': f'{NEXT}:{BETA}@{B}', 'context': f'{NEXT}:{NOTE}@{C}',
                                    'superseded': f'{OLD}:{GAMMA}@{A}', 'deleted': f'{OLD}:{ALPHA}@{A}',
                                    'new': f'{NEXT}:{DELTA}@{A}'})
            self.assertEqual(capsule['source'], 'accepted-git-only')
            self.assertEqual(capsule['before'], OLD)
            self.assertEqual(capsule['at'], NEXT)
            self.assertNotIn(LATEST, review.encode(capsule))
            rows = {entry['id']: entry for entry in capsule['evidence']}
            self.assertEqual(rows[refs['surviving']]['same_blob_before'], f'{OLD}:{BETA}@{B}')
            self.assertEqual(rows[refs['new']]['lines'], [1, 1])
            self.assertNotIn('trivial', rows[refs['new']]['excerpt'])
            self.assertEqual(rows[refs['context']]['excerpt_status'], 'public_note_context')
            return model_events(finding(capsule, [refs['deleted'], refs['surviving']]))

        self.model.side_effect = answer
        result = self.tick(replay=(OLD, NEXT))
        self.assertEqual(result['kind'], 'unverified-dependency-triage')
        self.assertEqual(result['model_proof']['model'], review.MODEL)
        self.assertIsNone(self.tick(replay=(OLD, NEXT)))
        self.model.assert_called_once()
        self.assertEqual(self.status()['checkpoint'], OLD)
        frozen = self.status((OLD, NEXT))
        self.assertEqual(frozen['checkpoint'], NEXT)
        self.assertEqual(frozen['attempts'][0]['result']['missing_bridge'], result['missing_bridge'])
        deleted = next(row for row in frozen['attempts'][0]['evidence'] if row['role'] == 'deleted')
        self.assertEqual((deleted['id'], deleted['lines']), (f'{OLD}:{ALPHA}@{A}', [1, 1]))
        with self.assertRaisesRegex(review.ReviewFence, 'already initialized'):
            self.tick(initialize=OLD)

    def test_explicit_older_initialize_catches_later_acceptance_without_replaying_history(self):
        self.archive.snapshots[NEXT] = {ALPHA: A}
        self.archive.tip = NEXT
        self.assertIsNone(self.tick(initialize=OLD))
        self.model.assert_not_called()
        self.assertEqual(self.status()['checkpoint'], OLD)
        self.assertIsNone(self.tick())
        self.model.assert_called_once()
        self.assertEqual(self.status()['checkpoint'], NEXT)
        self.assertEqual(self.status()['attempts'][0]['status'], 'no_action')

    def test_exact_replay_and_initialization_cannot_run_ahead_of_the_journal(self):
        with self.assertRaisesRegex(review.ReviewFence, 'ordered accepted snapshots'):
            self.tick(replay=(OLD, NEXT))
        with self.assertRaisesRegex(review.ReviewFence, 'ordered accepted snapshots'):
            self.tick(initialize=NEXT)
        self.model.assert_not_called()
        self.assertIsNone(self.status()['checkpoint'])

    def test_bounded_pages_keep_the_pending_pin_and_resume_remaining_paths_after_restart(self):
        self.tick()
        self.archive.snapshots[NEXT] = dict.fromkeys((ALPHA, BETA, GAMMA, DELTA, EPSILON), A)
        self.archive.snapshots[LATEST] = {**self.archive.snapshots[NEXT], ZETA: B}
        self.archive.tip = NEXT
        self.tick()
        self.model.assert_called_once()
        state = self.status()
        self.assertEqual((state['checkpoint'], state['pending_target'], state['remaining_changed_paths']), (OLD, NEXT, 1))
        self.assertEqual(state['next_paths'], [EPSILON])
        self.archive.tip = LATEST
        self.tick()
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.model.call_args.args[0]['at'], NEXT)
        self.assertEqual(self.status()['checkpoint'], NEXT)
        self.tick()
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(self.model.call_args.args[0]['at'], LATEST)
        self.tick()
        self.assertEqual(self.model.call_count, 3)

    def test_interrupted_intent_is_durable_requires_exact_retry_and_never_advances_early(self):
        self.tick()
        self.archive.tip = NEXT
        self.archive.snapshots[NEXT] = {ALPHA: B}
        self.model.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        initial = self.status()
        attempt = initial['fenced_attempt']
        self.assertEqual(initial['checkpoint'], OLD)
        self.assertEqual(initial['attempts'][0]['status'], 'launched')
        self.assertEqual(initial['next_paths'], [ALPHA])
        with self.assertRaisesRegex(review.ReviewFence, f'fenced by attempt {attempt}'):
            self.tick()
        with self.assertRaises(review.ReviewFence):
            self.tick(retry=attempt + 1)
        self.model.assert_called_once()
        self.model.side_effect = no_action
        self.tick(retry=attempt)
        final = self.status()
        self.assertEqual(final['checkpoint'], NEXT)
        self.assertIsNone(final['fenced_attempt'])
        self.assertEqual([entry['status'] for entry in final['attempts']], ['no_action', 'interrupted'])
        self.assertEqual(final['attempts'][0]['retry_of'], attempt)
        self.assertEqual(final['attempts'][0]['batch'], final['attempts'][1]['batch'])

    def test_unproven_citation_fences_without_persisting_raw_native_result(self):
        self.tick()
        self.archive.tip = NEXT
        self.archive.snapshots[NEXT] = {ALPHA: B}
        self.model.side_effect = lambda cap: model_events(finding(cap, ['unknown-raw-reviewer-payload']))
        with self.assertRaisesRegex(review.ReviewFence, 'cite supplied accepted IDs'):
            self.tick()
        state = self.status()
        self.assertEqual(state['checkpoint'], OLD)
        self.assertEqual(state['attempts'][0]['status'], 'rejected')
        self.assertIsNone(state['attempts'][0]['result'])
        self.assertNotIn('unknown-raw-reviewer-payload', review.encode(state))
        with self.assertRaises(review.ReviewFence):
            self.tick()
        self.model.assert_called_once()

    def test_scope_binds_state_and_denies_globs_and_hidden_paths(self):
        file = self.root / 'scope.json'
        scope = {'name': 'dependency', 'question': 'What changed?', 'paths': [sources.OUTSIDE], 'anchors': [NOTE]}
        file.write_text(json.dumps(scope), encoding='utf-8')
        parsed = review.load_scope(file)
        self.assertTrue(parsed.includes(ALPHA))
        self.assertFalse(parsed.includes(NOTE))
        for bad in [sources.OUTSIDE + 'L_dependency_*', 'lean/../secret.lean', 'lean/.secret.lean', '.workdir/file.lean']:
            with self.subTest(path=bad):
                file.write_text(json.dumps({**scope, 'paths': [bad]}), encoding='utf-8')
                with self.assertRaises(review.ReviewFence):
                    review.load_scope(file)
        self.tick()
        with self.assertRaisesRegex(review.ReviewFence, 'belongs to a different scope'):
            with review.state_db(self.state, self.source, parsed):
                self.fail('scope mismatch not fenced')


class DependencyProvenance(unittest.TestCase):
    def test_canonical_statement_at_late_line_excludes_earlier_helpers_comment_and_proof(self):
        prelude = ('private theorem helper : True := by trivial\n' * 12000
                   + '/- -- /- nested -/\ntheorem L_dependency_1 : False := by admit\n-/\n')
        header = 'theorem _root_.PEqualNP.Outside.L_dependency_1\n    (n : Nat) :\n    n = n'
        terminal = f'{header} := by\n  -- RAW_PROOF_BODY\n  rfl\n'
        row = review.statement_excerpt(ALPHA, (prelude + terminal).encode())
        self.assertEqual(row, {'excerpt_status': 'canonical_statement_excerpt', 'excerpt': header,
                               'lines': [12004, 12006], 'excerpt_truncated': False})

    def test_parser_rejects_fallback_tool_runtime_wrong_model_or_failed_stop(self):
        payload = {'batch': 'fixture', 'action': 'no_action'}
        for raw in (
            model_events(payload, model='gpt-6-luna'), model_events(payload, provider='custom'),
            model_events(payload, extra=({'type': 'model_fallback'},)),
            model_events(payload, extra=({'type': 'model_change', 'model': review.MODEL,
                                         'resolvedModelIsFallback': True},)),
            model_events(payload, extra=({'type': 'tool_execution_start'},)),
            model_events(payload, extra=({'type': 'message_update', 'assistantMessageEvent': {
                'type': 'toolCallStart'}},)),
            model_events(payload, extra=({'type': 'message_start', 'message': {
                'role': 'assistant', 'provider': 'openai-codex', 'model': 'gpt-6-luna'}},)),
            model_events(payload, stop='length'), model_events(payload) * 2,
        ):
            with self.subTest(raw=raw), self.assertRaises(review.ModelRejected):
                review.parse_omp_result(raw)
        parsed, proof = review.parse_omp_result(model_events(payload))
        self.assertEqual(parsed, payload)
        self.assertEqual(proof['model'], review.MODEL)
        self.assertFalse(proof['fallback_observed'])
        self.assertEqual(proof['tool_calls_observed'], 0)

    def test_archive_checks_the_published_pin_and_ignores_symlinks_and_advisory(self):
        archive = review.Archive(Path('/fixture/collection'))
        scope = review.Scope('test', 'Public question?', (sources.OUTSIDE,), (NOTE,))
        regular = f'100644 blob {A}\t{ALPHA}'.encode()
        symlink = f'120000 blob {B}\t{BETA}'.encode()
        note = f'100644 blob {C}\t{NOTE}'.encode()
        extra = f'100644 blob {C}\tprivate/lease.json'.encode()
        stream = Mock()
        stream.record.side_effect = [regular, symlink, note, extra, None]
        with patch.object(review, 'catalog_git') as git:
            git.return_value.__enter__.return_value = None, stream
            self.assertEqual(archive.inventory(NEXT, scope), {ALPHA: A, NOTE: C})
            self.assertIn(NEXT, git.call_args.args)
        with patch.object(sources, 'validate_store'), patch.object(archive, 'git', side_effect=(
                b'commit\n', b'commit\n', b'commit\n', b'', b'1\n', (NEXT + '\n').encode(),
                b'1\n', (OLD + '\n').encode())) as git:
            archive.verify_span(OLD, NEXT, LATEST)
            self.assertEqual([call.args for call in git.call_args_list[-5:]], [
                ('merge-base', '--is-ancestor', LATEST, review.ACCEPTED_REF),
                ('rev-list', '--first-parent', '--count', f'{NEXT}..{LATEST}'),
                ('rev-parse', '--verify', f'{LATEST}~1'),
                ('rev-list', '--first-parent', '--count', f'{OLD}..{NEXT}'),
                ('rev-parse', '--verify', f'{NEXT}~1'),
            ])
        with patch.object(archive, 'git', side_effect=(b'1\n', (OLD + '\n').encode())):
            with self.assertRaisesRegex(review.ReviewFence, 'first-parent'):
                archive._first_parent(NEXT, LATEST)


if __name__ == '__main__':
    unittest.main()
