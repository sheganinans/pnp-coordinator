"""Offline fixtures for the owner-only evidence subprocess."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha1, sha256
from importlib import import_module
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType, SimpleNamespace
from io import StringIO
import json
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

# Set PYTHONPATH to the installed reviewed legacy read-only component.
inbox = import_module('repair_inbox')
evidence = ModuleType('repair_evidence')
SourceFileLoader(evidence.__name__, str(Path(__file__).with_name('repair-evidence.py'))).exec_module(evidence)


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


fixture = SimpleNamespace(**{name: value for name, value in globals().copy().items()
                             if name.isupper() or name in {'inbox', 'log_lines', 'log_text'}})


class GleamRepairEvidence(unittest.TestCase):
    def setUp(self):
        f = fixture
        self.statement = '  ∀ n : Nat,\n    n = n\n'
        stmt = sha256(self.statement.encode()).hexdigest()
        self.request: dict[str, Any] = dict(
            run=f.RUN, pr=f.PR, head=f.HEAD, blob=f.BLOB, gap=f.GAP, path=f.PATH,
            digest=f.SOURCE_SHA, statement_sha256=stmt)
        self.run_meta = dict(id=f.RUN, run_attempt=1, workflow_id=f.inbox.WORKFLOW_ID,
                             path=f.inbox.WORKFLOW, head_sha=f.BASE, html_url=f.RUN_URL,
                             repository={'full_name': f.REPO}, head_repository={'full_name': f.REPO},
                             head_branch='main', status='completed', conclusion='failure',
                             event='workflow_dispatch', run_started_at=f.STARTED)
        self.job = dict(id=f.JOB, name='check', run_id=f.RUN, run_attempt=1, head_sha=f.BASE,
                        html_url=f.JOB_URL, status='completed', conclusion='failure', steps=[
                            dict(name=f.inbox.CHECK_STEP, number=11, status='completed', conclusion='success'),
                            dict(name=f.inbox.VERDICT_STEP, number=12, status='completed', conclusion='failure')])
        self.pr: dict[str, Any] = dict(
            number=f.PR, user={'login': f.OWNER}, state='open', merged=False, changed_files=1,
            base={'ref': 'main', 'sha': f.MAIN, 'repo': {'full_name': f.REPO}},
            head={'ref': f'{f.GAP}-{f.PIN[:16]}', 'sha': f.HEAD, 'repo': {'full_name': f.FORK}},
            body=f'Lease: {f.LEASE}\n', html_url=f'{f.inbox.WEB}/pull/{f.PR}')
        self.workflow_blob = 'e9552e26f3fd7f42d30287a1e561b9be4f03805e'
        self.responses: dict[str, Any] = {
            f.RUN_ROUTE: self.run_meta, f.JOB_ROUTE: {'total_count': 1, 'jobs': [self.job]},
            f.SOURCE_ROUTE: dict(type='file', path=f.inbox.WORKFLOW, sha=self.workflow_blob),
            f.LOG_ROUTE: f.log_text(f.log_lines(stmt=stmt)), f.PR_ROUTE: self.pr,
            f.FILES_ROUTE: [dict(filename=f.PATH, status='added', sha=f.BLOB)],
            'git/ref/heads/main': {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': f.MAIN}},
            f.PATH_ROUTE: None,
        }
        self.reads = []

    def api(self, route, **flags):
        f = fixture
        self.reads.append(route)
        self.assertEqual(flags, {'log': True} if route == f.LOG_ROUTE else
                         {'missing': True} if route == f.PATH_ROUTE else {})
        response = self.responses[route]
        return response() if callable(response) else response

    def cli(self, raw=None):
        out, err = StringIO(), StringIO()
        with patch('sys.stdin', StringIO((json.dumps(self.request) if raw is None else raw) + '\n')), \
                redirect_stdout(out), redirect_stderr(err):
            code = evidence.main([], api=self.api)
        return code, out.getvalue(), err.getvalue()

    def assert_withheld(self):
        self.assertEqual(self.cli(), (1, '', ''))

    def test_exact_receipt_and_fixed_read_routes(self):
        f = fixture
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out.count('\n'), 1)
        self.assertEqual(json.loads(out), dict(self.request, kind='check', verdict='REJECTED',
                                              attempt=1, checker_base=f.BASE, workflow_blob=self.workflow_blob))
        self.assertEqual(self.reads, [f.RUN_ROUTE, f.SOURCE_ROUTE, f.JOB_ROUTE, f.LOG_ROUTE,
                                      f.PR_ROUTE, f.FILES_ROUTE, 'git/ref/heads/main', f.PATH_ROUTE,
                                      f.RUN_ROUTE, f.PR_ROUTE])

    def test_refusal_fault_nonproof_and_wrong_exact_evidence(self):
        f = fixture
        for changes in ({'verdict': 'VERDICT: FAULT (checker exit 124)'},
                        {'verdict': 'VERDICT: REFUSED (the file was not checked)'}, {'kind': 'refute'},
                        {'pr': f.PR + 1}, {'head': '1' * 40}, {'blob': '2' * 40},
                        {'file_sha': '3' * 64}, {'base': '4' * 40},
                        {'stmt': sha256(self.statement.strip().encode()).hexdigest()}):
            with self.subTest(changes=changes):
                fields: dict[str, Any] = {'stmt': self.request['statement_sha256']} | changes
                self.responses[f.LOG_ROUTE] = f.log_text(f.log_lines(**fields))
                self.assert_withheld()
                self.assertNotIn(f.PR_ROUTE, self.reads)
                self.reads.clear()

    def test_incomplete_or_ambiguous_authoritative_log(self):
        f = fixture
        lines = f.log_lines(stmt=self.request['statement_sha256'])
        for malformed in (None, f.log_text(lines[:-2]), f.log_text(lines + lines)):
            with self.subTest(malformed=type(malformed).__name__):
                self.responses[f.LOG_ROUTE] = malformed
                self.assert_withheld()

    def test_wrong_provenance_withheld_before_log(self):
        f = fixture
        self.run_meta['id'] = f.RUN + 1
        self.assert_withheld()
        self.assertEqual(self.reads, [f.RUN_ROUTE])
        self.run_meta['id'] = f.RUN
        self.responses[f.SOURCE_ROUTE]['sha'] = 'f' * 40
        self.assert_withheld()
        self.assertNotIn(f.JOB_ROUTE, self.reads)
        self.responses[f.SOURCE_ROUTE]['sha'] = self.workflow_blob
        reader = dict(self.job, id=903, name='read', html_url=f.RUN_URL + '/job/903')
        self.responses[f.JOB_ROUTE] = {'total_count': 2, 'jobs': [self.job, reader]}
        self.assert_withheld()
        self.assertNotIn(f.LOG_ROUTE, self.reads)

    def test_stale_pr_and_rerun_withheld(self):
        f = fixture
        current = iter((self.pr, dict(self.pr, head=dict(self.pr['head'], sha='1' * 40))))
        self.responses[f.PR_ROUTE] = lambda: next(current)
        self.assert_withheld()
        self.responses[f.PR_ROUTE] = self.pr
        runs = iter((self.run_meta, dict(self.run_meta, run_attempt=2)))
        self.responses[f.RUN_ROUTE] = lambda: next(runs)
        self.assert_withheld()

    def test_settlement_and_malformed_request_fail_closed(self):
        f = fixture
        self.responses[f.PATH_ROUTE] = {'sha': f.BLOB}
        self.assert_withheld()
        self.reads.clear()
        raw = json.dumps(self.request)
        for bad in (raw + raw, raw[:-1] + f', "pr": {f.PR}' + '}', json.dumps(dict(self.request, pr=True)),
                    json.dumps(dict(self.request, path='../' + f.PATH))):
            with self.subTest(bad=bad):
                code, out, _ = self.cli(bad)
                self.assertEqual((code, out, self.reads), (1, '', []))


class DeskStep(unittest.TestCase):
    def cli(self, response, raw=None):
        out, err = StringIO(), StringIO()
        query = MagicMock(return_value=response)
        if isinstance(response, Exception):
            query.side_effect = response
        with patch('sys.stdin', StringIO(json.dumps({'gap': GAP}) + '\n' if raw is None else raw)), \
                redirect_stdout(out), redirect_stderr(err):
            code = evidence.main(['step'], public_step=query)
        return code, out.getvalue(), err.getvalue(), query

    def test_observed_open_and_leased_shapes_without_original_lease(self):
        observed = (
            dict(state='open', say='This step is open.'),
            dict(state='open', say='Reserved.', reason='reserved', next='/desk/next?handle=<your GitHub handle>'),
            dict(state='leased', say='Currently held.', holders=1, since='2026-11-30T18:29:20.579Z',
                 handed_back={'days': 7, 'total': 3, 'by_reason': {'other': 3}}),
        )
        for reply in observed:
            with self.subTest(reply=reply):
                code, out, err, query = self.cli(dict(reply, gap=GAP))
                self.assertEqual((code, err, out.count('\n')), (0, '', 1))
                self.assertEqual(json.loads(out), dict(gap=GAP, state=reply['state']))
                query.assert_called_once_with(GAP)

    def test_settlement_withdrawal_dead_and_unknown_fail_closed(self):
        active = dict(state='open', gap=GAP, say='Open')
        for reply in (None, {}, ['not applicable'], OSError('secret remote detail'),
                      dict(active, state='not_open', reason='not_listed'), dict(active, state='withdrawn'),
                      dict(active, state='future_state'), dict(active, reason='paused_dead'),
                      dict(active, reason='unannounced'), dict(active, withdrawn=True),
                      dict(active, state='leased', holders=0), dict(active, gap='L-meta-43')):
            with self.subTest(reply=reply):
                self.assertEqual(self.cli(reply)[:3], (1, '', ''))

    def test_bad_request_is_withheld_before_public_read(self):
        for raw in ('{}', '{}\n', '{"gap":"L-meta-42","gap":"L-meta-42"}\n',
                    '{"gap":"L-meta-42&other=value"}\n', ' ' * (evidence.MAX_REQUEST + 1) + '\n'):
            code, out, err, query = self.cli({}, raw)
            self.assertEqual((code, out, err), (1, '', ''))
            query.assert_not_called()

    def test_public_transport_only_gets_exact_url_without_proxy_or_redirect(self):
        with patch.object(evidence, 'build_opener') as build:
            opener = build.return_value
            response = opener.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"gap":"L-meta-42","state":"open","say":"Open"}'
            self.assertEqual(evidence._public_step(GAP)['gap'], GAP)
            request = opener.open.call_args.args[0]
            self.assertEqual((request.get_method(), request.full_url),
                             ('GET', 'https://pequalnp.com/desk/step?gap=L-meta-42'))
            self.assertEqual(dict(request.header_items()), {'Accept': 'application/json'})
            self.assertEqual(opener.open.call_args.kwargs, {'timeout': 6})
            response.read.assert_called_once_with(evidence.MAX_STEP + 1)
            proxy, redirect = build.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsNone(redirect.redirect_request(request, None, 302, '', {}, 'https://other.invalid'))
            for status, body in ((302, b'{}'), (200, b' ' * (evidence.MAX_STEP + 1)),
                                 (200, b'{"state":"open","state":"not_open"}')):
                with self.subTest(status=status, length=len(body)):
                    response.status, response.read.return_value = status, body
                    with self.assertRaises(ValueError):
                        evidence._public_step(GAP)


if __name__ == '__main__':
    unittest.main()
