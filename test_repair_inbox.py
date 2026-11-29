"""Offline exact-head repair tests with a real private journal and fixture GitHub reads."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha1, sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

import desk
import lifecycle
import repair_inbox as inbox


PR = 101
RUN = 901
JOB = 902
LEASE = '10000000-1000-4000-8000-000000000000'
GAP = 'L-meta-42'
PATH = 'lean/PEqualNP/Outside/L_meta_42.lean'
SOURCE = b'theorem fixture : True := trivial\n'
SOURCE_SHA = sha256(SOURCE).hexdigest()
BLOB = sha1(b'blob %d\0' % len(SOURCE) + SOURCE).hexdigest()
STATEMENT = sha256(b'True').hexdigest()
PIN, HEAD, BASE, MAIN = ('a' * 40, 'b' * 40, 'c' * 40, 'd' * 40)
OWNER, FORK, REPO = inbox.publish.OWNER, inbox.publish.FORK, inbox.publish.REPO
RUN_ROUTE = f'actions/runs/{RUN}'
JOB_ROUTE = f'{RUN_ROUTE}/attempts/1/jobs?per_page=2'
LOG_ROUTE = f'actions/jobs/{JOB}/logs'
SOURCE_ROUTE = f'contents/{inbox.WORKFLOW}?ref={BASE}'
PR_ROUTE = f'pulls/{PR}'
FILES_ROUTE = f'{PR_ROUTE}/files?per_page=2'
PATH_ROUTE = f'contents/{PATH}?ref={MAIN}'
COMMENT_ROUTE = f'issues/{PR}/comments?per_page=50'
RUN_URL = f'{inbox.WEB}/actions/runs/{RUN}'
JOB_URL = f'{RUN_URL}/job/{JOB}'
STARTED = '2026-11-26T14:54:52Z'


def log_lines(*, pr=PR, head=HEAD, blob=BLOB, base=BASE, author=OWNER, gap=GAP, file_sha=SOURCE_SHA,
              stmt=STATEMENT, kind='check', verdict='VERDICT: REJECTED (checker exit 1)'):
    outside = dict(pr=pr, lemma=gap, file=PATH, file_sha256=file_sha, statement_sha256=stmt, kind=kind)
    return [
        '##[group]Run some build shell code',
        '##[endgroup]',
        inbox.VERDICT_GROUP + ' whatever the build left on the runner\'s PATH.',
        '\x1b[36;1mecho "VERDICT: $verdict (checker exit $CODE)"\x1b[0m',
        '  PR: ' + str(pr),
        '  CODE: 1',
        '##[endgroup]',
        'OUTSIDE ' + json.dumps(outside),
        '::stop-commands::stop-token',
        '  | VERDICT: REJECTED (checker exit 1)',
        '  | head commit: ' + HEAD,
        '::stop-token::',
        '----- what was checked -----',
        f'pull request: {pr}   gap: {gap}   author (credit): {author}',
        f'head commit: {head}   file: {PATH}   content hash: {blob}',
        f'base commit: {base}   statement sha256: {stmt}',
        "Merge only while the pull request's head is still the head commit above.",
        verdict,
        '##[error]Process completed with exit code 1.',
    ]


def log_text(lines):
    return ''.join(f'2026-11-26T14:54:52.6801044Z {line}\r\n' for line in lines)


class RepairInbox(unittest.TestCase):
    def setUp(self):
        parent = inbox.WORK / 'verify' / 'rejection-inbox'
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=parent, prefix='unittest.')
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.run_path = self.work / 'runs' / 'L-meta-42-current'
        self.run_path.mkdir(parents=True)
        directory = desk._desk_directory(self.work)
        receipt = dict(gap=dict(id=GAP, file=PATH, module='PEqualNP.Outside.L_meta_42', statement='True',
                                imports=[], kind='check'), lease={'id': LEASE}, internal='private marker')
        ready = dict(ready_at='2026-11-26T14:50:00+00:00', base=PIN, gap=GAP, mode='check', verifier=PIN,
                     path=PATH, git_blob=BLOB, statement_sha256=STATEMENT, validation='pinned-build')
        with desk._journal(directory, create=True) as db, db:
            db.execute(lifecycle.SCHEMA)
            # A completed release is not a veto for the post-submission repair handoff.
            db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                       (LEASE, GAP, json.dumps(receipt), 1795700000, 'released'))
            db.execute('''INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,reason,submitted_at,
                                              source,source_sha,ready,commit_sha,pr)
                          VALUES(?,?,?,?,'submitted',1,'submitted',?,?,?,?,?,?)''',
                       (LEASE, b'private capability hash', str(self.run_path), PIN, 1795700000,
                        SOURCE, SOURCE_SHA, json.dumps(ready), HEAD, PR))
        self.run_meta = dict(id=RUN, run_attempt=1, workflow_id=inbox.WORKFLOW_ID, path=inbox.WORKFLOW, head_sha=BASE,
                             html_url=RUN_URL, repository={'full_name': REPO}, head_repository={'full_name': REPO},
                             head_branch='main', status='completed', conclusion='failure', event='workflow_dispatch',
                             run_started_at=STARTED)
        self.job: dict[str, Any] = dict(
            id=JOB, name='check', run_id=RUN, run_attempt=1, head_sha=BASE, html_url=JOB_URL,
            status='completed', conclusion='failure', steps=[
                dict(name=inbox.CHECK_STEP, number=11, status='completed', conclusion='success'),
                dict(name=inbox.VERDICT_STEP, number=12, status='completed', conclusion='failure')])
        self.pr: dict[str, Any] = dict(
            number=PR, user={'login': OWNER}, state='open', merged=False, changed_files=1,
            base={'ref': 'main', 'sha': MAIN, 'repo': {'full_name': REPO}},
            head={'ref': f'{GAP}-{SOURCE_SHA[:16]}', 'sha': HEAD, 'repo': {'full_name': FORK}},
            body=f'Lease: {LEASE}\n', html_url=f'{inbox.WEB}/pull/{PR}')
        self.responses: dict[str, Any] = {
            RUN_ROUTE: self.run_meta, JOB_ROUTE: {'total_count': 1, 'jobs': [self.job]},
            LOG_ROUTE: log_text(log_lines()), PR_ROUTE: self.pr,
            SOURCE_ROUTE: dict(type='file', path=inbox.WORKFLOW, sha='e9552e26f3fd7f42d30287a1e561b9be4f03805e'),
            FILES_ROUTE: [dict(filename=PATH, status='added', sha=BLOB)],
            'git/ref/heads/main': {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': MAIN}},
            PATH_ROUTE: None, COMMENT_ROUTE: [],
        }
        self.reads = []

    def api(self, route, **flags):
        self.reads.append(route)
        if route.startswith(f'actions/workflows/{inbox.WORKFLOW_ID}/runs?'):
            self.assertIn(f'per_page={inbox.SCAN_LIMIT}', route)
            self.assertIn('created=%3E%3D', route)
            return {'total_count': 99, 'workflow_runs': [self.run_meta]}
        self.assertEqual(flags, {'log': True} if route == LOG_ROUTE else {'missing': True} if route == PATH_ROUTE else {})
        value = self.responses[route]
        return value() if callable(value) else value

    def scan(self):
        return inbox.scan(self.work, api=self.api, runs=[RUN])

    def assert_not_retained(self):
        self.assertEqual(self.scan()['pending'], [])
        self.assertFalse(inbox.inbox_path(self.work).exists())

    def test_current_reviewed_rejection_retains_redacted_exact_handoff(self):
        original = (self.work / 'desk' / 'state.sqlite3').read_bytes()
        seen = {}
        result = inbox.scan(self.work, api=self.api, seen=seen)
        self.assertEqual((result['runs_considered'], result['bounded'], result['issues']), (1, True, []))
        notice, = result['pending']
        self.assertEqual((notice['pr'], notice['head'], notice['revision']), (PR, HEAD, 1))
        self.assertEqual(notice['log'], JOB_URL + '#step:12:1')
        self.assertEqual(notice['workflow'], f'{inbox.WEB}/blob/{BASE}/{inbox.WORKFLOW}')
        self.assertEqual(notice['lead_note'], f'{self.work.name}/runs/{self.run_path.name}/work.md')
        self.assertEqual((notice['candidate_sha256'], notice['candidate_path'], notice['blob']), (SOURCE_SHA, PATH, BLOB))
        data = inbox.inbox_path(self.work).read_bytes()
        for value in (LEASE.encode(), b'private marker', b'private capability hash', SOURCE):
            self.assertNotIn(value, data)
        self.assertEqual((self.work / 'desk' / 'state.sqlite3').read_bytes(), original)
        self.reads.clear()
        self.assertEqual(inbox.scan(self.work, api=self.api, seen=seen)['pending'], [notice])
        self.assertNotIn(LOG_ROUTE, self.reads)

    def test_advisory_or_wrong_provenance_does_not_count(self):
        for field, value in (('event', 'pull_request_target'), ('path', '.github/workflows/advisory.yml'),
                             ('head_repository', {'full_name': FORK}), ('head_branch', 'topic'),
                             ('workflow_id', inbox.WORKFLOW_ID + 1)):
            with self.subTest(field=field), patch.dict(self.run_meta, {field: value}):
                self.assert_not_retained()
                self.assertNotIn(JOB_ROUTE, self.reads)
        with patch.dict(self.responses[SOURCE_ROUTE], {'sha': '8' * 40}):
            self.assertEqual(self.scan()['issues'], [f'run-{RUN}-rejection-not-corroborated'])
            self.assertFalse(inbox.inbox_path(self.work).exists())

    def test_fault_incomplete_wrong_and_stale_checker_evidence(self):
        mutations: tuple[dict[str, Any], ...] = (
            dict(head=HEAD[:10]), dict(head='e' * 40), dict(blob='e' * 40), dict(base=MAIN),
            dict(file_sha='e' * 64), dict(stmt='e' * 64), dict(kind='refute'), dict(pr=PR + 1),
            dict(author='other-user'), dict(verdict='VERDICT: FAULT (checker exit 3)'),
            dict(verdict='VERDICT: REFUSED (before any build)'), dict(verdict=''))
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.responses[LOG_ROUTE] = log_text(log_lines(**mutation))
                self.assert_not_retained()
        for missing in (7, 12, 15, 17):
            with self.subTest(missing=missing):
                lines = log_lines()
                lines.pop(missing)
                self.responses[LOG_ROUTE] = log_text(lines)
                outcome = self.scan()
                self.assertEqual(outcome['pending'], [])
                self.assertEqual(outcome['issues'], [f'run-{RUN}-rejection-not-corroborated'])

    def test_generic_failed_run_and_wrong_attempt_job_do_not_count(self):
        with patch.dict(self.job['steps'][0], {'conclusion': 'skipped'}):
            self.assert_not_retained()
            self.assertNotIn(LOG_ROUTE, self.reads)
        with patch.dict(self.job, {'run_attempt': 2}):
            self.assert_not_retained()
            self.assertNotIn(LOG_ROUTE, self.reads)

    def test_reviewed_workflow_reads_only_failed_check_with_skipped_reader(self):
        reader = dict(self.job, id=JOB + 1, name='read', conclusion='skipped',
                      html_url=f'{RUN_URL}/job/{JOB + 1}', steps=[])
        self.responses[JOB_ROUTE] = {'total_count': 2, 'jobs': [reader, self.job]}
        self.responses[SOURCE_ROUTE]['sha'] = '45d8ad449ee9af2c870b0c8074b46740e5bb8d1c'
        for field, value in (('conclusion', 'failure'), ('run_attempt', 2), ('name', 'unreviewed')):
            with self.subTest(field=field), patch.dict(reader, {field: value}):
                self.assert_not_retained()
                self.assertNotIn(LOG_ROUTE, self.reads)
        notice, = self.scan()['pending']
        self.assertEqual((notice['pr'], notice['head'], notice['log']), (PR, HEAD, JOB_URL + '#step:12:1'))

    def test_reader_only_failure_is_not_a_rejection_or_scan_fault(self):
        reader = dict(self.job, id=JOB + 1, name='read', conclusion='failure',
                      html_url=f'{RUN_URL}/job/{JOB + 1}', steps=[])
        checker = dict(self.job, conclusion='success',
                       steps=[dict(step, conclusion='success') for step in self.job['steps']])
        self.responses[JOB_ROUTE] = {'total_count': 2, 'jobs': [reader, checker]}
        result = self.scan()
        self.assertEqual((result['issues'], result['pending']), ([], []))
        self.assertNotIn(LOG_ROUTE, self.reads)

    def test_only_submitted_exact_frozen_journal_job_is_eligible(self):
        directory = desk._desk_directory(self.work)
        with desk._journal(directory) as db, db:
            db.execute("UPDATE lead_job SET phase='pr_pending'")
        self.assert_not_retained()
        with desk._journal(directory) as db, db:
            db.execute("UPDATE lead_job SET phase='submitted', source=?", (b'not the frozen source',))
        self.assert_not_retained()

    def test_must_still_be_exact_open_one_file_and_unsettled(self):
        for mutation in (dict(state='closed'), dict(merged=True), dict(changed_files=2), dict(body=''),
                         dict(user={'login': 'impostor'}), dict(head={**self.pr['head'], 'sha': 'e' * 40})):
            with self.subTest(mutation=mutation), patch.dict(self.pr, mutation):
                self.assert_not_retained()
        for route, response in ((FILES_ROUTE, [dict(filename=PATH, status='modified', sha=BLOB)]),
                                (FILES_ROUTE, [dict(filename=PATH, status='added', sha=MAIN)]),
                                (PATH_ROUTE, {'type': 'file', 'sha': BLOB})):
            with self.subTest(route=route, response=response), patch.dict(self.responses, {route: response}):
                self.assert_not_retained()
        # A move after the exact file check must also suppress the notice.
        states = iter([self.pr, {**self.pr, 'state': 'closed'}])
        with patch.dict(self.responses, {PR_ROUTE: lambda: next(states)}):
            self.assert_not_retained()

    def test_compaction_rechecks_and_does_not_ack_without_handoff(self):
        notice, = self.scan()['pending']
        self.assertEqual(inbox.pending(self.work, self.api), ([notice], []))
        with patch.dict(self.run_meta, {'run_attempt': 2}):
            self.assertEqual(inbox.pending(self.work, self.api),
                             ([], [{'pr': PR, 'reason': 'checker-attempt-no-longer-current'}]))
        with patch.dict(self.pr, {'state': 'closed'}):
            self.assertEqual(inbox.pending(self.work, self.api),
                             ([], [{'pr': PR, 'reason': 'submission-no-longer-current'}]))
        with patch.dict(self.responses, {PATH_ROUTE: lambda: self.responses['unavailable']}):
            self.assertEqual(inbox.pending(self.work, self.api), ([], [{'pr': PR, 'reason': 'could-not-revalidate'}]))
        with self.assertRaises(inbox.ObservationError):
            inbox.ack(self.work, PR, 2, HEAD, 'OriginalLead')
        self.assertEqual(inbox.pending(self.work, self.api), ([notice], []))
        inbox.ack(self.work, PR, 1, HEAD, 'OriginalLead')
        self.assertEqual(self.scan()['pending'], [])
        inbox.ack(self.work, PR, 1, HEAD, 'OriginalLead')
        with self.assertRaises(inbox.ObservationError):
            inbox.ack(self.work, PR, 1, HEAD, 'NotTheLead')

    def test_successive_exact_keys_dedup_without_clearing_newer_revision(self):
        first, = self.scan()['pending']
        inbox.retain(self.work, dict(first, checker_attempt=2, checker_started='2026-11-26T14:56:00Z'))
        inbox.retain(self.work, first)
        with inbox.open_inbox(self.work) as db:
            evidence, = db.execute('SELECT evidence FROM notice').fetchone()
        self.assertEqual(json.loads(evidence)['checker_attempt'], 2)
        inbox.retain(self.work, dict(first, revision=2, head='e' * 40))
        inbox.ack(self.work, PR, 1, HEAD, 'OriginalLead')
        with inbox.open_inbox(self.work) as db:
            self.assertEqual(db.execute('SELECT revision,handed_to FROM notice ORDER BY revision').fetchall(),
                             [(1, 'OriginalLead'), (2, None)])

    def test_comment_is_only_a_scoped_discovery_hint(self):
        body = f'Checked on the base repository at commit `{HEAD[:10]}`.\n\n**REJECTED**\n\nRun: {RUN_URL}'
        self.responses[COMMENT_ROUTE] = [dict(user=dict(login='imposter', id=5, type='User'), body=body)]
        self.assertEqual(inbox.scan(self.work, api=self.api, prs=[PR])['runs_considered'], 0)
        self.responses[COMMENT_ROUTE][0]['user'] = dict(login='pequalnp-intake[bot]', id=360790873, type='Bot')
        exact = self.responses[LOG_ROUTE]
        self.responses[LOG_ROUTE] = log_text(log_lines(head=HEAD[:10]))
        self.assertEqual(inbox.scan(self.work, api=self.api, prs=[PR])['pending'], [])
        self.responses[LOG_ROUTE] = exact
        self.assertEqual(len(inbox.scan(self.work, api=self.api, prs=[PR])['pending']), 1)

    def test_absence_is_only_definite_http_404_at_the_accepted_pin(self):
        def reply(status, code):
            return code, f'HTTP/2.0 {status}\nContent-Type: application/json\r\n\r\n{{"status":"{status}"}}'.encode(), b''

        with (patch.object(inbox.publish, '_tool', return_value='gh'),
              patch.object(inbox.publish, '_network_env', return_value={}),
              patch.object(inbox.publish, '_exec') as execute):
            execute.return_value = reply(404, 1)
            self.assertIsNone(inbox.get(PATH_ROUTE, missing=True))
            self.assertIn('--method', execute.call_args.args[0])
            self.assertIn('GET', execute.call_args.args[0])
            for status, code in ((403, 1), (500, 1), (404, 0), (200, 1)):
                with self.subTest(status=status, code=code):
                    execute.return_value = reply(status, code)
                    with self.assertRaises(inbox.ObservationError):
                        inbox.get(PATH_ROUTE, missing=True)

    def feedback_api(self, *, comment=(), review=(), inline=()):
        rows = {'comment': comment, 'review': review, 'inline': inline}

        def read(route):
            self.reads.append(route)
            if route == PR_ROUTE:
                return self.pr
            for kind, path, _ in inbox.FEEDBACK_ROUTES:
                if route == path.format(pr=PR) + f'?per_page={inbox.FEEDBACK_PAGE}&page=1':
                    return list(rows[kind])
            self.fail(f'out-of-scope GitHub read: {route}')

        return read

    def test_watch_reports_rejection_scan_outage_once_then_recovery(self):
        def snapshot(issues=(), withheld=()):
            return dict(pending=[], issues=issues, withheld=withheld)

        scans = [snapshot(('exact-rejection-unavailable',)), snapshot(('another-read-fault',)),
                 snapshot(withheld=(PR,)), snapshot()]
        out = StringIO()
        with (patch.object(inbox, 'WORK', self.work),
              patch.object(inbox, 'scan', side_effect=scans),
              patch.object(inbox, 'feedback_scan', return_value=[]),
              patch.object(inbox.time, 'sleep', side_effect=[None, None, None, KeyboardInterrupt]),
              redirect_stdout(StringIO()), redirect_stderr(out)):
            self.assertEqual(inbox.main(['watch']), 0)
        reports = [json.loads(line.removeprefix('repair inbox health ')) for line in out.getvalue().splitlines()]
        self.assertEqual(reports, [
            {'state': 'incomplete', 'issues': 1, 'withheld': 0},
            {'state': 'current', 'issues': 0, 'withheld': 0},
        ])

    def test_format_hold_and_reviews_wake_main_without_creating_a_rejection(self):
        common = dict(user={'login': 'brilliant-hq', 'id': 264814072}, author_association='COLLABORATOR')
        hold = dict(common, id=11, updated_at=STARTED, body='Nothing is needed; held for format review')
        review = dict(common, id=12, submitted_at=STARTED, state='CHANGES_REQUESTED',
                      commit_id=HEAD, body='Use the requested format in the checked file.')
        inline = dict(common, id=13, updated_at=STARTED, commit_id=HEAD, body='Format this line only')
        owner_note = dict(hold, id=14, user={'login': OWNER})
        read = self.feedback_api(comment=(hold, owner_note), review=(review,), inline=(inline,))
        scan_feedback = inbox.feedback_scan
        out = StringIO()
        with (patch.object(inbox, 'WORK', self.work),
              patch.object(inbox, 'scan', return_value=dict(pending=[], issues=[], withheld=[])),
              patch.object(inbox, 'feedback_scan', side_effect=lambda work: scan_feedback(work, api=read)),
              patch.object(inbox.time, 'sleep', side_effect=KeyboardInterrupt),
              redirect_stdout(out)):
            self.assertEqual(inbox.main(['watch']), 0)
        self.assertEqual(out.getvalue().splitlines(), [
            'repair inbox ready', 'github feedback pending {"count": 3, "latest": 3}'])
        items = inbox.feedback_pending(self.work)
        self.assertEqual([(r['kind'], r['state'], r['event_head'], r['url'].split('#')[1]) for r in items],
                         [('comment', 'commented', None, 'issuecomment-11'),
                          ('review', 'CHANGES_REQUESTED', HEAD, 'pullrequestreview-12'),
                          ('inline', 'commented', HEAD, 'discussion_r13')])
        self.assertTrue(all(r['observed_head'] == HEAD and r['actor_id'] == 264814072 for r in items))
        self.assertNotIn(hold['body'], json.dumps(items))
        self.assertEqual(self.reads, [PR_ROUTE, *(route.format(pr=PR) + '?per_page=30&page=1'
                                                  for _, route, _ in inbox.FEEDBACK_ROUTES)])
        self.assertEqual(inbox.pending(self.work, self.api), ([], []))
        inbox.feedback_review(self.work, items[0]['id'], 'no-action', None)
        with self.assertRaises(inbox.ObservationError):
            inbox.feedback_review(self.work, items[1]['id'], 'routed', None)
        inbox.feedback_review(self.work, items[1]['id'], 'routed', 'ExactRepairJob')
        self.assertEqual(inbox.feedback_scan(self.work, api=read), [])
        self.assertEqual(inbox.feedback_pending(self.work), items[2:])

    def test_open_feedback_gets_a_bounded_share_without_skipping_closed(self):
        now = 1795800000
        open_prs = set(range(PR, PR + 23))
        closed_prs = set(range(1000, 1169))
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr,polled,closed) VALUES (?,?,?)',
                           [(number, now - 1, None) for number in sorted(open_prs)] +
                           [(number, now - 100, now - 120) for number in sorted(closed_prs)] +
                           [(2000, None, now - inbox.FEEDBACK_CLOSED_GRACE - 1)])
        first_open, first_closed = set(), set()
        calls = []

        def read(route):
            calls.append(route)
            parts = route.split('/')
            number = int(parts[1])
            self.assertIn(number, open_prs | closed_prs)
            if len(parts) == 2:
                return dict(self.pr, number=number, html_url=f'{inbox.WEB}/pull/{number}',
                            state='open' if number in open_prs else 'closed', closed_at=STARTED,
                            updated_at=STARTED)
            if number == PR and route == f'issues/{PR}/comments?per_page=30&page=1':
                return [dict(id=95, updated_at=STARTED, user={'login': 'someone'}, body='Review found an issue.')]
            self.assertIn(route, [path.format(pr=number) + '?per_page=30&page=1'
                                  for _, path, _ in inbox.FEEDBACK_ROUTES])
            return []

        discovered = None
        for tick in range(12):
            calls.clear()
            self.assertEqual(inbox.feedback_scan(self.work, api=read, clock=lambda: now + tick * 90), [])
            pulls = {int(route.split('/')[1]) for route in calls if route.count('/') == 1}
            self.assertEqual((len(calls), len(pulls), len(pulls & closed_prs)), (12, 3, 1))
            first_open.update(pulls & open_prs)
            first_closed.update(pulls & closed_prs)
            if discovered is None and inbox.feedback_pending(self.work, PR):
                discovered = tick
        self.assertEqual(first_open, open_prs)
        self.assertEqual(len(first_closed), 12)
        self.assertIsNotNone(discovered)
        item, = inbox.feedback_pending(self.work, PR)
        self.assertEqual(item['url'], f'{inbox.WEB}/pull/{PR}#issuecomment-95')

    def test_closed_turn_runs_when_deadline_allows_only_one_pr(self):
        now = 1795800000
        closed = 102
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr,polled,closed) VALUES (?,?,?)',
                           [(PR, now - 1, None), (closed, now - 1, now - 2)])
        calls = []

        def read(route):
            calls.append(route)
            if route == PR_ROUTE:
                return self.pr
            self.assertEqual(route, f'pulls/{closed}')
            return dict(self.pr, number=closed, html_url=f'{inbox.WEB}/pull/{closed}',
                        state='closed', closed_at=STARTED, updated_at=STARTED)

        for tick, number in enumerate((PR, closed, PR, closed)):
            calls.clear()
            with patch.object(inbox.time, 'monotonic', side_effect=lambda: 21 if calls else 0):
                self.assertEqual(inbox.feedback_scan(self.work, api=read, clock=lambda: now + 90 * tick), [])
            self.assertEqual(calls, [f'pulls/{number}'])

    def test_only_exact_current_rejection_loses_the_preference_slot(self):
        self.assertEqual(len(self.scan()['pending']), 1)
        now = 1795800000
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr,polled,closed) VALUES (?,?,?)',
                           [(102, now - 10, None), (PR, now - 9, None), (103, now - 8, None),
                            (104, now - 20, now - 120)])

        def selected():
            return {row['pr'] for row in inbox._feedback_targets(self.work, now, ())}

        self.assertEqual(selected(), {102, 103, 104})
        with desk._journal(desk._desk_directory(self.work)) as db, db:
            db.execute('UPDATE lead_job SET revision=2,commit_sha=? WHERE pr=?', ('f' * 40, PR))
        self.assertEqual(selected(), {102, PR, 104})

    def test_feedback_pagination_persists_and_edits_supersede_unread_versions(self):
        first = dict(id=31, user={'login': 'another-user'}, updated_at=STARTED, body='old')
        edited = dict(first, body='new')
        second = dict(first, id=32, body='later page')

        def read(route):
            if route == f'issues/{PR}/comments?per_page=2&page=1':
                return [first, dict(first, id=30, user={'login': OWNER})]
            if route == f'issues/{PR}/comments?per_page=2&page=2':
                return [second]
            return default(route)

        default = self.feedback_api()
        with patch.object(inbox, 'FEEDBACK_PAGE', 2):
            self.assertEqual(inbox.feedback_scan(self.work, api=read), [])
            old, = inbox.feedback_pending(self.work)
            self.assertEqual(inbox.feedback_scan(self.work, api=read), [])
            self.assertEqual(len(inbox.feedback_pending(self.work)), 2)
            first = edited
            self.assertEqual(inbox.feedback_scan(self.work, api=read), [])
        items = inbox.feedback_pending(self.work)
        self.assertEqual([r['url'].split('#')[1] for r in items], ['issuecomment-32', 'issuecomment-31'])
        self.assertNotEqual(items[-1]['revision'], old['revision'])
        with self.assertRaises(inbox.ObservationError):
            inbox.feedback_review(self.work, old['id'], 'no-action', None)

    def test_feedback_ignores_other_forks_and_retains_owned_merge_disposition(self):
        self.pr['head']['repo']['full_name'] = 'someone-else/pequalnp-proofs'
        self.assertEqual(inbox.feedback_scan(self.work, api=self.feedback_api(), numbers=(PR,)), [f'{PR}:identity'])
        self.assertEqual(self.reads, [PR_ROUTE])
        self.assertEqual(inbox.feedback_pending(self.work), [])
        self.pr['head']['repo']['full_name'] = FORK
        self.pr.update(state='closed', merged=True, closed_at=STARTED, updated_at=STARTED)
        clock = lambda: 1795800000
        self.assertEqual(inbox.feedback_scan(self.work, api=self.feedback_api(), clock=clock), [])
        merged, = inbox.feedback_pending(self.work, PR)
        self.assertEqual((merged['kind'], merged['state'], merged['observed_head']), ('disposition', 'merged', HEAD))
        self.reads.clear()
        self.assertEqual(inbox.feedback_scan(self.work, api=self.feedback_api(),
                                            clock=lambda: clock() + 8 * 86400), [])
        self.assertEqual(self.reads, [])
        self.assertEqual(inbox.feedback_pending(self.work, PR), [merged])


if __name__ == '__main__':
    unittest.main()
