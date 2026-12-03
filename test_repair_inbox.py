"""Offline exact-head repair tests with a real private journal and fixture GitHub reads."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from hashlib import sha1, sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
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
            self.assertEqual(self.scan()['issues'], [f'run-{RUN}-attempt-1-workflow-unreviewed:{BASE}:' + '8' * 40])
            self.assertFalse(inbox.inbox_path(self.work).exists())

    def test_scan_distinguishes_log_read_failure_from_rejection(self):
        def unavailable():
            raise inbox.ObservationError('private GitHub payload')

        self.responses[LOG_ROUTE] = unavailable
        result = self.scan()
        self.assertEqual(result['issues'], [f'run-{RUN}-attempt-1-github-read-unavailable:{LOG_ROUTE}'])
        self.assertEqual((result['pending'], result['withheld']), ([], []))
        self.assertFalse(inbox.inbox_path(self.work).exists())
        output = StringIO()
        with (patch.object(inbox, 'WORK', self.work),
              patch.object(inbox, 'scan', return_value=result),
              patch.object(inbox, 'feedback_scan', return_value=[]),
              patch.object(inbox.time, 'sleep', side_effect=[None, KeyboardInterrupt]),
              redirect_stderr(output), redirect_stdout(StringIO())):
            self.assertEqual(inbox.main(['watch']), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            'repair inbox evidence incomplete ' + json.dumps(dict(issues=result['issues'], withheld=[]))])

    def test_reviewed_current_workflow_requires_exact_standard_hosted_runner(self):
        blob = '55be704a4ff4116266e3013a9ddb1eeddb96f837'
        self.responses[SOURCE_ROUTE]['sha'] = blob
        hosted = dict(labels=['ubuntu-24.04'], runner_group_id=0, runner_group_name='GitHub Actions')
        variants = (
            {},
            dict(hosted, labels=['pnp-gcp']),
            dict(hosted, runner_group_id=None),
            dict(hosted, runner_group_id=False),
            dict(hosted, runner_group_name='Shadow Group'),
        )
        for runner in variants:
            with self.subTest(runner=runner), patch.dict(self.job, runner):
                result = self.scan()
                self.assertEqual(result['issues'], [f'run-{RUN}-attempt-1-runner-unreviewed:{BASE}:{blob}'])
                self.assertEqual(result['pending'], [])
                self.assertFalse(inbox.inbox_path(self.work).exists())
        with patch.dict(self.job, hosted):
            result = self.scan()
        self.assertEqual(result['issues'], [])
        notice, = result['pending']
        self.assertEqual((notice['pr'], notice['head'], notice['checker_attempt'], notice['log']),
                         (PR, HEAD, 1, JOB_URL + '#step:12:1'))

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
        self.responses[SOURCE_ROUTE]['sha'] = '540cbb0477c989538c6bacce0ce2ef9c49c70b0c'
        for field, value in (('conclusion', 'failure'), ('run_attempt', 2), ('name', 'unreviewed')):
            with self.subTest(field=field), patch.dict(reader, {field: value}):
                self.assert_not_retained()
                self.assertNotIn(LOG_ROUTE, self.reads)
        notice, = self.scan()['pending']
        self.assertEqual((notice['pr'], notice['head'], notice['log']), (PR, HEAD, JOB_URL + '#step:12:1'))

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

    def test_format_hold_and_reviews_wake_main_without_creating_a_rejection(self):
        common = dict(user={'login': 'brilliant-hq', 'id': 264814072}, author_association='COLLABORATOR')
        hold = dict(common, id=11, updated_at=STARTED, body='Nothing is needed; held for format review')
        review = dict(common, id=12, submitted_at=STARTED, state='CHANGES_REQUESTED',
                      commit_id=HEAD, body='Use the requested format in the checked file.')
        inline = dict(common, id=13, updated_at=STARTED, commit_id=HEAD, body='Format this line only')
        owner_note = dict(hold, id=14, user={'login': OWNER})
        read = self.feedback_api(comment=(hold, owner_note), review=(review,), inline=(inline,))
        out = StringIO()
        with (patch.object(inbox, 'WORK', self.work),
              patch.object(inbox, 'scan', return_value=dict(pending=[], issues=[], withheld=[])),
              patch.object(inbox, 'get', side_effect=lambda route, **_: read(route)),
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

    def feedback_alerts(self, *urls):
        path = self.work / 'github-alerts.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            # Match the existing live github_alerts.py event table; no producer or network is needed.
            db.execute('''CREATE TABLE IF NOT EXISTS event (
                seq INTEGER PRIMARY KEY, at TEXT NOT NULL, url TEXT NOT NULL,
                revision TEXT NOT NULL, signal TEXT NOT NULL, UNIQUE(at,url,revision))''')
            db.executemany('''INSERT INTO event(at,url,revision,signal)
                VALUES (?,?,printf('%064x',(SELECT coalesce(max(seq),0)+1 FROM event)),'participating thread')''',
                           ((STARTED, url) for url in urls))
        return path

    def test_ledger_writer_commits_during_feedback_inbox_and_github_waits(self):
        alerts = self.feedback_alerts(f'{inbox.WEB}/pull/{PR}')
        now = int(datetime.fromisoformat(STARTED).timestamp())
        ledger = self.work / 'desk' / 'state.sqlite3'
        open_inbox = inbox.open_inbox
        with open_inbox(self.work) as db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
        committing, fetching, resume = Event(), Event(), Event()

        @contextmanager
        def observe_commit(work):
            with open_inbox(work) as db:
                db.set_trace_callback(lambda sql: committing.set() if sql == 'COMMIT' else None)
                yield db

        read = self.feedback_api()

        def api(route):
            if route == PR_ROUTE:
                fetching.set()
                if not resume.wait(5):
                    raise AssertionError('test did not release the GitHub read')
            return read(route)

        def commit_ledger():
            with closing(sqlite3.connect(ledger, timeout=0)) as db, db:
                db.execute('UPDATE lead_job SET submitted_at=submitted_at+1 WHERE lease=?', (LEASE,))

        with ThreadPoolExecutor(1) as pool, patch.object(inbox, 'open_inbox', observe_commit):
            try:
                # A separate inbox reader forces the target enrollment COMMIT to wait.
                with closing(sqlite3.connect(inbox.inbox_path(self.work))) as reader:
                    reader.execute('BEGIN')
                    reader.execute('SELECT pr FROM feedback_pr').fetchall()
                    future = pool.submit(inbox.feedback_scan, self.work, api=api, clock=lambda: now, alert_state=alerts)
                    self.assertTrue(committing.wait(5), 'feedback did not reach enrollment COMMIT')
                    commit_ledger()
                self.assertTrue(fetching.wait(5), 'feedback did not reach GitHub')
                commit_ledger()
                self.feedback_alerts(f'{inbox.WEB}/pull/{PR}')
            finally:
                resume.set()
            self.assertEqual(future.result(timeout=5), [])

    def test_watch_prioritizes_changed_owned_prs_with_423_targets(self):
        now = int(datetime.fromisoformat(STARTED).timestamp())
        pull = f'{inbox.WEB}/pull/'
        alerts = self.feedback_alerts(pull + str(PR), pull + str(PR), pull + '999',
                                     pull + '621#issuecomment-1', f'{inbox.WEB}/issues/620',
                                     'https://github.com/other/repo/pull/619', pull + '200', pull + '201')
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr,polled) VALUES (?,?)',
                           ((number, now - 1 if number in (PR, 200, 201) else 1)
                            for number in (PR, *range(200, 622))))
        comment = dict(id=45, user={'login': 'someone'}, updated_at=STARTED, author_association='NONE',
                       body='**REJECTED**; this assertion is not checker evidence')
        reads = []

        def read(route, **kwargs):
            number = int(route.split('/')[1])
            if route == f'pulls/{number}':
                reads.append(number)
                self.assertGreater(kwargs['deadline'], 0)
                return dict(self.pr, number=number, html_url=pull + str(number))
            return [comment] if route == f'issues/{PR}/comments?per_page=30&page=1' else []

        scan_feedback = inbox.feedback_scan
        out = StringIO()
        with (patch.object(inbox, 'WORK', self.work),
              patch.dict(inbox.os.environ, {'PNP_GITHUB_ALERT_STATE': str(alerts)}),
              patch.object(inbox.time, 'sleep', side_effect=KeyboardInterrupt),
              patch.object(inbox, 'scan', return_value=dict(pending=[], issues=[], withheld=[])),
              patch.object(inbox, 'get', side_effect=read),
              patch.object(inbox, 'feedback_scan',
                           side_effect=lambda work, **opts: scan_feedback(work, clock=lambda: now, **opts)),
              redirect_stdout(out)):
            self.assertEqual(inbox.main(['watch']), 0)
        self.assertEqual(reads, [PR, 621, 200])
        self.assertIn('github feedback pending {"count": 1, "latest": 1}', out.getvalue())
        item, = inbox.feedback_pending(self.work)
        self.assertEqual((item['actor'], item['association'], item['event_head'], item['observed_head']),
                         ('someone', 'NONE', None, HEAD))
        self.assertNotIn(comment['body'], json.dumps(item))
        self.assertEqual(inbox.pending(self.work, self.api), ([], []))

        # A queued third PR survives the watch invocation. Another notification for
        # an unchanged comment rechecks its exact PR but cannot create a new alert.
        self.feedback_alerts(pull + str(PR))
        with patch.object(inbox, 'get', side_effect=read):
            reads.clear()
            self.assertEqual(inbox.feedback_scan(self.work, clock=lambda: now + 90, alert_state=alerts), [])
            self.assertEqual(reads, [201, 620, PR])
            self.assertEqual(inbox.feedback_pending(self.work), [item])
            reads.clear()
            self.assertEqual(inbox.feedback_scan(self.work, clock=lambda: now + 180, alert_state=alerts), [])
            self.assertEqual(reads, [619, 618, 617])

    def test_watch_remembers_separate_alert_journal_across_launches(self):
        alerts = self.feedback_alerts()
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.execute('INSERT INTO feedback_hint_cursor VALUES (1,789)')
        with (patch.object(inbox, 'WORK', self.work),
              patch.object(inbox.time, 'sleep', side_effect=KeyboardInterrupt),
              patch.object(inbox, 'scan', return_value=dict(pending=[], issues=[], withheld=[])),
              patch.object(inbox, 'feedback_scan', return_value=[]) as scan,
              redirect_stdout(StringIO())):
            with patch.dict(inbox.os.environ, {'PNP_GITHUB_ALERT_STATE': str(alerts)}):
                self.assertEqual(inbox.main(['watch']), 0)
            with patch.dict(inbox.os.environ):
                inbox.os.environ.pop('PNP_GITHUB_ALERT_STATE', None)
                self.assertEqual(inbox.main(['watch']), 0)
            self.assertEqual([call.kwargs['alert_state'] for call in scan.call_args_list], [alerts, alerts])
        with inbox.open_inbox(self.work) as db:
            self.assertEqual(db.execute('SELECT seq FROM feedback_hint_cursor').fetchone(), (789,))

    def test_changed_pr_stays_prioritized_until_feedback_pages_wrap(self):
        now = int(datetime.fromisoformat(STARTED).timestamp())
        pull = f'{inbox.WEB}/pull/'
        alerts = self.feedback_alerts(pull + str(PR))
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr,polled) VALUES (?,?)',
                           ((number, now - 1 if number == PR else 1) for number in (PR, *range(200, 622))))
        requested = []
        comment = dict(id=80, user={'login': 'someone'}, updated_at=STARTED, body='**REJECTED**')
        comment_route = f'issues/{PR}/comments?per_page=30&page='

        def read(route):
            number = int(route.split('/')[1])
            if route == f'pulls/{number}':
                requested.append(number)
                return dict(self.pr, number=number, html_url=pull + str(number))
            if number == PR:
                requested.append(route)
            if route == comment_route + '1':
                return [dict(comment, id=index, user={'login': OWNER}) for index in range(1, 31)]
            return [comment] if route == comment_route + '2' else []

        def sweep(elapsed):
            requested.clear()
            self.assertEqual(inbox.feedback_scan(self.work, api=read, clock=lambda: now + elapsed,
                                                 alert_state=alerts), [])

        sweep(0)
        self.assertIn(comment_route + '1', requested)
        self.assertEqual(inbox.feedback_pending(self.work), [])
        sweep(90)
        self.assertEqual(requested, [PR, comment_route + '2', 619, 618])
        item, = inbox.feedback_pending(self.work)
        self.assertEqual(item['url'], pull + f'{PR}#issuecomment-80')
        self.assertEqual(inbox.pending(self.work, self.api), ([], []))
        sweep(180)
        self.assertEqual(requested, [617, 616, 615])

    def test_alert_hint_requires_owned_identity_and_retries_within_shared_budget(self):
        now = int(datetime.fromisoformat(STARTED).timestamp())
        alerts = self.feedback_alerts(f'{inbox.WEB}/pull/{PR}')
        with inbox.open_inbox(self.work) as db, db:
            db.executescript(inbox.FEEDBACK_SCHEMA)
            db.executemany('INSERT INTO feedback_pr(pr) VALUES (?)', ((200,), (201,)))
        tick = 0.0
        slow = True
        good_pr = self.pr
        wrong_fork = dict(self.pr, head=dict(self.pr['head'], repo={'full_name': 'other/repo'}))
        read_pr = self.feedback_api(comment=(dict(id=46, updated_at=STARTED),))

        def read(route, *, deadline):
            nonlocal tick
            if route == PR_ROUTE and slow:
                self.assertLessEqual(deadline, inbox.FEEDBACK_SECONDS / inbox.FEEDBACK_BATCH)
                tick += deadline
                raise inbox.ObservationError('GitHub timed out')
            if route.startswith((PR_ROUTE, f'issues/{PR}/')):
                return read_pr(route)
            number = int(route.split('/')[1])
            if route == f'pulls/{number}':
                return dict(good_pr, number=number, html_url=f'{inbox.WEB}/pull/{number}')
            return []

        with (patch.object(inbox.time, 'monotonic', side_effect=lambda: tick),
              patch.object(inbox, 'get', side_effect=read)):
            scan = lambda step: inbox.feedback_scan(self.work, clock=lambda: now + step, alert_state=alerts)
            self.assertEqual(scan(0), [f'{PR}:identity'])
            with inbox.open_inbox(self.work) as db:
                self.assertEqual(db.execute('SELECT pr FROM feedback_pr WHERE polled=? ORDER BY pr', (now,)).fetchall(),
                                 [(PR,), (200,), (201,)])
            slow = False
            self.pr = wrong_fork
            self.assertEqual(scan(90), [f'{PR}:identity'])
            self.assertEqual(self.reads, [PR_ROUTE])
            self.assertEqual(inbox.feedback_pending(self.work), [])
            self.pr = good_pr
            self.assertEqual(scan(180), [])
            item, = inbox.feedback_pending(self.work)
            self.assertEqual((item['url'], item['actor'], item['event_head']),
                             (f'{inbox.WEB}/pull/{PR}#issuecomment-46', None, None))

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
