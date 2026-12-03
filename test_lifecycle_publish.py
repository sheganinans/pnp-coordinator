from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
from pathlib import Path
from shlex import quote
import shutil
import subprocess
import tempfile
import sys
from threading import Event
import unittest
from unittest.mock import call, patch

import check
import lifecycle_publish as publish
import race

GAP = 'L-meta-999999999'
PATH = 'lean/PEqualNP/Outside/L_meta_999999999.lean'
MODULE = 'PEqualNP.Outside.L_meta_999999999'
SOURCE = b'theorem PEqualNP.Outside.L_meta_999999999 : True := by trivial\n'
PIN = 'a' * 40
COMMIT = 'b' * 40
MERGE = 'c' * 40
STATEMENT = 'True'
BRANCH = f'{GAP}-{hashlib.sha256(SOURCE).hexdigest()[:16]}'
URL = f'https://github.com/{publish.REPO}/pull/17'
LEASE = '00000000-0000-0000-0000-000000000042'


def candidate(pin=PIN):
    receipt = {'gap': {'id': GAP, 'module': MODULE, 'file': PATH, 'kind': 'check',
                       'statement': STATEMENT, 'imports': [], 'reductions': True, 'private_internal': 'secret'},
               'lease': {'id': LEASE, 'internal': 'secret'}}
    return {'gap': GAP, 'base': pin, 'source': SOURCE, 'source_sha': hashlib.sha256(SOURCE).hexdigest(),
            'lease': LEASE, 'receipt': json.dumps(receipt).encode(), 'submitted_at': 1_790_000_000.2}


def _outside_candidate():
    job = candidate()
    receipt = json.loads(job['receipt'])
    receipt['gap']['imports'] = ['Mathlib', 'PEqualNP.Outside.L_meta_1']
    job['receipt'] = json.dumps(receipt).encode()
    return job


def readiness(pin=PIN):
    return {'ready_at': '2026-11-26T05:00:00+00:00', 'base': pin, 'gap': GAP, 'mode': 'check',
            'verifier': pin, 'path': PATH, 'git_blob': hashlib.sha1(b'blob %d\0' % len(SOURCE) + SOURCE).hexdigest(),
            'statement_sha256': hashlib.sha256(STATEMENT.encode()).hexdigest()}


def pull_request(**fields):
    return {'number': 17, 'user': {'login': publish.OWNER}, 'html_url': URL,
            'base': {'ref': 'main', 'repo': {'full_name': publish.REPO}, 'sha': PIN},
            'head': {'ref': BRANCH, 'repo': {'full_name': publish.FORK}, 'sha': COMMIT},
            'changed_files': 1, 'state': 'open', 'merged': False, 'body': f'Lease: {LEASE}\n', **fields}


class PublicationBoundaries(unittest.TestCase):
    def work(self):
        scratch = race.ROOT / '.workdir' / 'verify' / 'upstream-controls'
        scratch.mkdir(parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(fixture.cleanup)
        return Path(fixture.name)

    def authority(self, work, gap):
        path = work / 'authority.json'
        path.write_text(json.dumps({'handle': publish.desk.HANDLE, 'not_before': 0, 'retired': [],
                                    'handoff': 'offline publication fixture',
                                    'legacy_fences': {'another': False, 'leases': [], 'publication_gaps': [gap]}}))
        path.chmod(0o600)

    def test_receipt_projection_drops_all_nonchecker_metadata(self):
        self.assertEqual(publish._gap(candidate()), {'id': GAP, 'module': MODULE, 'file': PATH, 'kind': 'check',
                                                     'statement': STATEMENT, 'imports': []})
        with self.assertRaises(publish.PublishError):
            publish._ready(candidate(), {**readiness(), 'git_blob': COMMIT})
        with self.assertRaises(publish.PublishError):
            publish._ready(candidate(), {**readiness(), 'unexpected': 'not part of the checker result'})

    def test_prove_receipt_matches_check_readiness_but_not_refute(self):
        job = candidate()
        receipt = json.loads(job['receipt'])
        receipt['gap']['kind'] = 'prove'
        job['receipt'] = original = json.dumps(receipt).encode()
        publish._ready(job, readiness())
        self.assertEqual(job['receipt'], original)
        with self.assertRaises(publish.PublishError):
            publish._ready(job, readiness() | {'mode': 'refute'})

    def test_isolated_checker_rejects_verifier_as_candidate_tree(self):
        root = self.work()
        for name in ('check.py', 'brief.py', 'proof.sh'):
            shutil.copy2(race.ROOT / name, root / name)
        verifier = root / '.workdir' / 'proofs'
        verifier.mkdir(parents=True)
        receipt = root / 'receipt.json'
        receipt.write_bytes(candidate()['receipt'])
        result = subprocess.run(
            [sys.executable, '-E', '-B', str(root / 'check.py'), '--tree', str(verifier),
             '--receipt', str(receipt), '--build-only'],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('use a separate proof worktree under .workdir, never the checker checkout', result.stderr)

    def test_rejection_requires_pinned_checker_verdict_and_status(self):
        verdict = 'REJECTED (does-not-compile): thought the theorem was True'
        self.assertEqual(publish._rejection(1, f'error: source\n{verdict}\noptional trailing stderr\n'), verdict)
        self.assertEqual(publish._rejection(1, 'REFUSED: wrong imports\nREFUSED: ... and 3 more\n'),
                         'REFUSED: wrong imports')
        self.assertIsNone(publish._rejection(1, 'bwrap: failed to set up namespace\n'))
        self.assertIsNone(publish._rejection(3, f'CHECKER FAULT: build crashed\n{verdict}\n'))

    def test_wall_deadline_is_distinct_from_a_child_exit_124(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        stage = work / 'verify' / 'deadline'
        sandbox = [sys.executable, '-c', 'import time; time.sleep(60)']
        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', return_value=(PIN, None, None, None)),
              patch.object(publish, '_sandbox', return_value=sandbox) as command,
              patch.object(publish, 'CHECK_TIMEOUT', 1)):
            with self.assertRaisesRegex(publish.CheckTimedOut, 'no verdict'):
                publish.verify(work, candidate(), stage)
            self.assertIn('timed out after 1s', (stage / 'check.log').read_text())
            self.assertFalse((stage / 'publisher-ready.json').exists())
            (timings_path,) = stage.glob('attempt.*/check-timings.json')
            timings = json.loads(timings_path.read_text())
            self.assertEqual(set(timings), {'staging_s', 'sandbox_s'})
            self.assertGreaterEqual(timings['staging_s'], 0)
            self.assertGreaterEqual(timings['sandbox_s'], 1)
            command.return_value = [sys.executable, '-c', 'raise SystemExit(124)']
            with patch.object(publish, 'CHECK_TIMEOUT', 10):
                with self.assertRaisesRegex(publish.PublishError, r'exit 124') as result:
                    publish.verify(work, candidate(), stage)
            self.assertNotIsInstance(result.exception, publish.CheckTimedOut)

    def test_build_deadline_uses_guard_closure_not_direct_import_count(self):
        root = self.work()
        closure = root / 'outside-imports.txt'
        closure.write_text('')
        self.assertEqual(check._build_budget(root), 1200)
        closure.write_text('PEqualNP.Outside.L_meta_1\nPEqualNP.Outside.L_meta_2\n')
        self.assertEqual(check._build_budget(root), 1680)
        closure.write_text(''.join(f'PEqualNP.Outside.L_meta_{i}\n' for i in range(16)))
        self.assertEqual(check._build_budget(root), 2700)

    def test_isolated_build_reports_real_deadline_not_literal_exit_124(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        # Run the real build wrapper in a child process with a one-second
        # budget and a shell stand-in for Lake; no Lean or network is needed.
        script = work / 'proof.sh'
        script.write_text(f"exec {quote(sys.executable)} -c 'import time; time.sleep(30)'\n")
        (work / 'outside-imports.txt').touch()
        path = str(Path(shutil.which('bash')).parent)
        program = f'''
from pathlib import Path
import check
check.ROOT = Path({str(work)!r})
check.BUILD_TIMEOUT_BASE = 1
with (check.ROOT / 'test.lock').open('ab') as lock:
    check._build_only({{'file': {PATH!r}, 'module': {MODULE!r}}}, check.ROOT / 'source',
                      check.ROOT, {{'PATH': {path!r}}}, lock)
'''
        sandbox = [sys.executable, '-B', '-c', f'import sys; sys.path.insert(0, {str(race.ROOT)!r});\n' + program]
        stage = work / 'verify' / 'build-deadline'
        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', return_value=(PIN, None, None, None)),
              patch.object(publish, '_sandbox', return_value=sandbox),
              patch.object(publish, 'CHECK_TIMEOUT', 5)):
            with self.assertRaisesRegex(publish.CheckTimedOut, 'isolated build exceeded 1s; no verdict'):
                publish.verify(work, candidate(), stage)
            self.assertIn('pinned build timed out after 1s', (stage / 'check.log').read_text())
            script.write_text('exit 124\n')
            with self.assertRaisesRegex(publish.PublishError, 'did not produce readiness') as result:
                publish.verify(work, candidate(), stage)
            self.assertNotIsInstance(result.exception, publish.CheckTimedOut)
            self.assertFalse((stage / 'publisher-ready.json').exists())

    def test_opt_in_runs_exact_sandbox_then_validates_pinned_readiness(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        stage = work / 'verify' / 'capped-ready'
        job = candidate()
        control = publish.CheckControl()
        control.resources = (16 * 1024**3, 0)
        sandbox = ['/trusted/bwrap', '--clearenv', '--', '/trusted/verifier']
        ready = readiness() | {'validation': 'pinned-build'}

        def prepare(_work, attempt, *_args):
            tree = attempt / 'tree'
            source = tree / PATH
            source.parent.mkdir(parents=True)
            source.write_bytes(SOURCE)
            return PIN, tree, None, None

        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', side_effect=prepare),
              patch.object(publish, '_sandbox', return_value=sandbox),
              patch.object(publish, '_tool', return_value='/trusted/env') as tool,
              patch.object(publish, '_exec') as uncapped,
              patch.object(publish.checker_unit, 'run',
                           return_value=('exited', 0, json.dumps(ready).encode(), b'diagnostic')) as capped):
            self.assertEqual(publish.verify(work, job, stage, control), ready)
        uncapped.assert_not_called()
        tool.assert_called_once_with('env')
        args = capped.call_args.args
        self.assertEqual(args[:1], (sandbox,))
        self.assertEqual(args[2:], (work / 'verifier.lock', job['source_sha'], control.resources, control, '/trusted/env'))
        self.assertEqual((stage / 'check.log').read_text(), 'diagnostic')
        self.assertTrue((stage / 'publisher-ready.json').is_file())

    def test_full_preparation_queues_without_serializing_sparse_preparation_or_sandboxes(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        first, waiting, sparse = (work / 'verify' / name for name in ('full-first', 'full-waiting', 'sparse'))
        full, core = _outside_candidate(), candidate()
        control = publish.CheckControl()
        first_preparing, full_waiting, first_running = Event(), Event(), Event()
        release_prepare, release_checker = Event(), Event()
        wait = control.requested.wait
        ready = readiness() | {'validation': 'pinned-build'}

        def observe_wait(seconds):
            full_waiting.set()
            return wait(seconds)

        def prepare(_work, attempt, job, *_args):
            if attempt.parent == first:
                first_preparing.set()
                self.assertTrue(release_prepare.wait(10), 'first preparation was not released')
            tree = attempt / 'tree'
            source = tree / PATH
            source.parent.mkdir(parents=True)
            source.write_bytes(job['source'])
            return PIN, tree, None, None

        def run(_argv, attempt, *_args):
            if attempt.parent == first:
                first_running.set()
                self.assertTrue(release_checker.wait(10), 'first checker was not released')
            return 0, json.dumps(ready).encode(), b''

        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', side_effect=prepare),
              patch.object(publish, '_sandbox', return_value=[]),
              patch.object(publish, '_run_isolated', side_effect=run),
              patch.object(control.requested, 'wait', side_effect=observe_wait),
              ThreadPoolExecutor(3) as pool):
            try:
                running = pool.submit(publish.verify, work, full, first, publish.CheckControl())
                self.assertTrue(first_preparing.wait(10))
                queued = pool.submit(publish.verify, work, full, waiting, control)
                self.assertTrue(full_waiting.wait(10))
                self.assertEqual(pool.submit(publish.verify, work, core, sparse).result(10), ready)
                release_prepare.set()
                self.assertTrue(first_running.wait(10))
                self.assertEqual(queued.result(10), ready)
            finally:
                release_prepare.set()
                release_checker.set()
            self.assertEqual(running.result(10), ready)

    def test_cancelled_full_preparation_waiter_never_touches_verifier_or_runs_checker(self):
        work = self.work()
        stage = work / 'verify' / 'cancelled-preparation'
        control = publish.CheckControl()
        with ((work / 'verifier-prepare.lock').open('ab') as lock,
              patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare') as prepare,
              patch.object(publish, '_run_isolated') as run,
              patch.object(control.requested, 'wait', side_effect=lambda _: control.requested.set()) as wait):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(publish.CheckCancelled, 'cancelled before sandbox; no verdict'):
                publish.verify(work, _outside_candidate(), stage, control)
        wait.assert_called_once()
        prepare.assert_not_called()
        run.assert_not_called()
        self.assertFalse((work / 'verifier.lock').exists())
        self.assertFalse((stage / 'publisher-ready.json').exists())

    def test_capped_uncertainty_retains_mount_inputs_lock_and_revision_fence(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        stage = work / 'verify' / 'capped-unknown'
        job = candidate()
        control = publish.CheckControl()
        control.resources = (16 * 1024**3, 0)

        def prepare(_work, attempt, *_args):
            tree = attempt / 'tree'
            source = tree / PATH
            source.parent.mkdir(parents=True)
            source.write_bytes(SOURCE)
            return PIN, tree, None, None

        def fail(_argv, attempt, _lock, source_sha, _resources, control, _env, **_kwargs):
            (attempt / 'check-unit.json').write_text(json.dumps({'status': 'pending', 'source_sha256': source_sha}))
            control.child_running = True
            raise publish.checker_unit.UnitFault('exact unit reaping is unproved', b'REJECTED (test): not a verdict')

        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', side_effect=prepare) as staged,
              patch.object(publish, '_sandbox', return_value=['/trusted/bwrap']),
              patch.object(publish, '_tool', return_value='/trusted/env'),
              patch.object(publish.checker_unit, 'run', side_effect=fail) as capped):
            with self.assertRaisesRegex(publish.PublishError, 'reaping is unproved') as result:
                publish.verify(work, job, stage, control)
            self.assertNotIsInstance(result.exception, (publish.Rejected, publish.CheckTimedOut, publish.CheckCancelled))
            with self.assertRaisesRegex(publish.PublishError, 'previous checker infrastructure fault'):
                publish.verify(work, job, stage)  # Even a restarted unconfigured process must not relaunch it.
        self.addCleanup(control._verifier_lock.close)
        self.assertTrue(control.child_running)
        self.assertTrue(control.faulted)
        capped.assert_called_once()
        staged.assert_called_once()
        (attempt,) = stage.glob('attempt.*')
        self.assertEqual((attempt / 'tree' / PATH).read_bytes(), job['source'])
        self.assertTrue(list(attempt.glob('defs.*')))
        self.assertFalse((stage / 'publisher-ready.json').exists())
        self.assertIn('reaping is unproved', (stage / 'check.log').read_text())
        with (work / 'verifier.lock').open('ab') as lock, self.assertRaises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @patch.object(publish, '_gh_request')
    def test_actor_is_checked_with_authenticated_user_route(self, gh):
        gh.return_value = {'login': publish.OWNER}
        publish.confirm_actor()
        gh.assert_called_once_with('GET', 'user')
        gh.return_value = {'login': 'unrelated'}
        with self.assertRaisesRegex(publish.PublishError, 'fixed publication owner'):
            publish.confirm_actor()

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git', return_value=(124, b'', b''))
    @patch.object(publish, '_gh_request')
    def test_git_timeout_rest_confirms_exact_commit_without_push(self, gh, ssh, _assert_commit):
        gh.return_value = {'ref': f'refs/heads/{BRANCH}',
                           'object': {'type': 'commit', 'sha': COMMIT}}
        self.assertTrue(publish.find_push(self.work(), candidate(), COMMIT))
        self.assertEqual(ssh.call_count, 1)
        gh.assert_called_once_with('GET', f'repos/{publish.FORK}/git/ref/heads/{BRANCH}')

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git', return_value=(124, b'', b''))
    @patch.object(publish, '_gh_request')
    def test_rest_failure_never_establishes_absence_or_repeats_push(self, gh, ssh, _assert_commit):
        gh.side_effect = publish.ReadUnavailable('HTTP 404 or unreadable response')
        with self.assertRaises(publish.ReadUnavailable):
            publish.find_push(self.work(), candidate(), COMMIT)
        self.assertEqual(ssh.call_count, 1)

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git', return_value=(124, b'', b''))
    @patch.object(publish, '_gh_request')
    def test_rest_wrong_ref_commit_or_object_type_remains_fenced(self, gh, ssh, _assert_commit):
        for ref, kind, sha in [(f'refs/heads/{BRANCH}', 'commit', MERGE),
                               ('refs/heads/unrelated', 'commit', COMMIT),
                               (f'refs/heads/{BRANCH}', 'tag', COMMIT)]:
            with self.subTest(ref=ref, kind=kind, sha=sha):
                gh.return_value = {'ref': ref, 'object': {'type': kind, 'sha': sha}}
                with self.assertRaises(publish.PublishError):
                    publish.find_push(self.work(), candidate(), COMMIT)
        self.assertEqual(ssh.call_count, 3)

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    @patch.object(publish, '_gh_request')
    def test_rest_first_exact_positive_avoids_ssh_but_404_requires_ssh(self, gh, ssh, _assert_commit):
        work = self.work()
        ref = f'refs/heads/{BRANCH}'
        gh.return_value = {'ref': ref, 'object': {'type': 'commit', 'sha': COMMIT}}
        self.assertTrue(publish.find_push(work, candidate(), COMMIT, prefer_rest=True))
        ssh.assert_not_called()
        gh.side_effect = publish.ReadUnavailable('404')
        ssh.return_value = (2, b'', b'')
        self.assertIs(publish.find_push(work, candidate(), COMMIT, prefer_rest=True), False)
        ssh.assert_called_once_with(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH,
                                    ref, deadline=publish.GH_TIMEOUT)
        ssh.reset_mock()
        gh.side_effect = publish.ReadUnavailable('429', retry_after=180)
        with self.assertRaises(publish.ReadUnavailable) as exc:
            publish.find_push(work, candidate(), COMMIT, prefer_rest=True)
        self.assertEqual(exc.exception.retry_after, 180)
        ssh.assert_not_called()

    @patch.object(publish, '_ssh_git', return_value=(124, b'', b'private transport diagnostic'))
    def test_ambiguous_push_send_uses_one_fixed_write_and_no_inline_read(self, ssh):
        work = self.work()
        self.authority(work, GAP + '0')
        ref = f'refs/heads/{BRANCH}'
        trace = publish.ForkPushTrace(preflight_ref='absent')
        with self.assertRaisesRegex(publish.PublishError, 'fixed fork push: command failed') as exc:
            publish.send_push(work, candidate(), COMMIT, trace=trace)
        self.assertNotIn('private transport diagnostic', str(exc.exception))
        ssh.assert_called_once_with(work, '-c', 'push.negotiate=true', 'push', '--porcelain', '--no-verify',
                                    '--no-follow-tags', publish.FORK_SSH, f'{COMMIT}:{ref}',
                                    deadline=publish.GIT_FETCH, fork_trace=trace)
        self.assertEqual(trace.outcome, 'ambiguous')

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    def test_wrong_existing_ssh_ref_never_reports_absence(self, ssh, _assert_commit):
        work = self.work()
        ref = f'refs/heads/{BRANCH}'
        ssh.return_value = (0, f'{MERGE}\t{ref}\n'.encode(), b'')
        with self.assertRaisesRegex(publish.PublishError, 'ref differs'):
            publish.find_push(work, candidate(), COMMIT)
        ssh.assert_called_once_with(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH,
                                    ref, deadline=publish.GH_TIMEOUT)

    @patch.object(publish, '_ssh_git')
    def test_stop_after_exact_ref_read_prevents_fork_write(self, ssh):
        work = self.work()
        stopped = publish.desk.upstream.Accepted(PIN, True)
        with (patch.object(publish.desk.upstream, 'accepted', return_value=stopped),
              self.assertRaises(publish.desk._UpstreamStopped)):
            publish.send_push(work, candidate(), COMMIT, trace=publish.ForkPushTrace(preflight_ref='absent'))
        ssh.assert_not_called()

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    def test_fence_observed_after_ref_lookup_prevents_push_but_allows_exact_readback(self, ssh, _assert_commit):
        work = self.work()
        self.authority(work, GAP)
        ref = f'refs/heads/{BRANCH}'
        with self.assertRaises(publish.desk.DeskError):
            publish.send_push(work, candidate(), COMMIT, trace=publish.ForkPushTrace(preflight_ref='absent'))
        ssh.assert_not_called()
        ssh.return_value = (0, f'{COMMIT}\t{ref}\n'.encode(), b'')
        self.assertTrue(publish.find_push(work, candidate(), COMMIT))
        ssh.assert_called_once_with(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH,
                                    ref, deadline=publish.GH_TIMEOUT)

    @patch.object(publish, '_tool', return_value=Path('/trusted/gh'))
    @patch.object(publish, '_exec')
    def test_github_get_reads_headers_without_logging_retry_payload(self, execute, _tool):
        execute.return_value = (1, b'HTTP/2.0 429 Too Many Requests\r\nRetry-After: 133\r\n\r\n',
                                b'private server diagnostic')
        with self.assertRaises(publish.ReadUnavailable) as limited:
            publish._gh_request('GET', 'user')
        self.assertEqual(limited.exception.retry_after, 133)
        self.assertEqual(str(limited.exception), 'GitHub GET: rate limited')
        self.assertIn('--include', execute.call_args.args[0])
        execute.return_value = (0, b'HTTP/2.0 200 OK\nContent-Type: application/json\n\n{"login":"test"}', b'')
        self.assertEqual(publish._gh_request('GET', 'user'), {'login': 'test'})

    @patch.object(publish, '_gh')
    def test_ambiguous_creation_is_one_fixed_post(self, gh):
        gh.side_effect = publish.PublishError('response lost')
        with self.assertRaises(publish.PublishError):
            publish.create_pr(None, candidate(), COMMIT)
        gh.assert_called_once_with('POST', 'pulls', ('title', GAP), ('head', f'{publish.OWNER}:{BRANCH}'),
                                   ('base', 'main'), ('body', f'Lease: {LEASE}\n'))

    @patch.object(publish, '_gh')
    def test_create_refuses_a_different_lease_before_mutation(self, gh):
        with self.assertRaisesRegex(publish.PublishError, 'does not match the private journal'):
            publish.create_pr(None, {**candidate(), 'lease': '00000000-0000-0000-0000-000000000043'}, COMMIT)
        gh.assert_not_called()

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_gh')
    def test_find_and_confirm_require_exact_pr_and_blob(self, gh, _assert_commit):
        gh.return_value = [pull_request()]
        self.assertEqual(publish.find_pr(None, candidate(), COMMIT), 17)
        gh.assert_called_once_with('GET', 'pulls', ('state', 'all'), ('head', f'{publish.OWNER}:{BRANCH}'),
                                   ('base', 'main'), ('per_page', '2'))
        gh.return_value = [pull_request(user={'login': 'unrelated'})]
        with self.assertRaisesRegex(publish.PublishError, 'identity differs'):
            publish.find_pr(None, candidate(), COMMIT)
        gh.return_value = [pull_request(body='')]
        with self.assertRaisesRegex(publish.PublishError, 'exact lease'):
            publish.find_pr(None, candidate(), COMMIT)
        gh.return_value = [pull_request(), pull_request(number=18)]
        with self.assertRaisesRegex(publish.PublishError, 'ambiguous'):
            publish.find_pr(None, candidate(), COMMIT)
        gh.side_effect = [pull_request(state='closed')]
        with self.assertRaisesRegex(publish.PublishError, 'open or merged'):
            publish.confirm_pr(None, candidate(), readiness(), COMMIT, 17)
        gh.side_effect = [pull_request(), [{'filename': PATH, 'status': 'added', 'sha': MERGE}]]
        with self.assertRaisesRegex(publish.PublishError, 'checked blob'):
            publish.confirm_pr(None, candidate(), readiness(), COMMIT, 17)
        blob = readiness()['git_blob']
        gh.side_effect = [pull_request(state='closed', merged=True, merge_commit_sha=MERGE),
                          [{'filename': PATH, 'status': 'added', 'sha': blob}], {'sha': blob}]
        self.assertEqual(publish.confirm_pr(None, candidate(), readiness(), COMMIT, 17), URL)
        self.assertEqual(gh.call_args, call('GET', f'contents/{PATH}', ('ref', MERGE)))


class TrustedGitDeadline(unittest.TestCase):
    def test_timeout_reports_phase_but_child_exit_124_is_an_ordinary_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            tool = tree / 'fixture-git'
            tool.write_text('#!/bin/sh\nprintf "private diagnostic\\n" >&2\n'
                            f'if [ "$3" = wait ]; then exec {quote(sys.executable)} '
                            '-c "import time; time.sleep(30)"; fi\nexit 124\n')
            tool.chmod(0o700)
            label = 'candidate checkout'
            with patch.object(publish, '_tool', return_value=tool):
                with self.assertRaisesRegex(publish.PublishError, r'^candidate checkout: timed out after 0\.1s$'):
                    publish._git(tree, 'wait', 'private argument', deadline=0.1, label=label)
                with self.assertRaisesRegex(publish.PublishError, r'^candidate checkout: command failed \(exit 124\)$'):
                    publish._git(tree, 'exit', 'private argument', label=label)


@unittest.skipUnless(shutil.which('git'), 'local Git required')
class LocalCommit(unittest.TestCase):
    def test_preparation_shares_current_accepted_objects_but_not_attempt_metadata(self):
        git = Path(shutil.which('git')).resolve()
        with tempfile.TemporaryDirectory() as tmp, patch.object(publish, '_tool', return_value=git):
            root = Path(tmp)
            work = root / '.workdir'
            base, runtime = work / 'proofs', work / 'runtime'
            (base / 'lean').mkdir(parents=True)
            runtime.mkdir()
            pubgit = publish._git
            pubgit(base, 'init', '-q', '--object-format=sha1', '--template=')
            pubgit(base, 'config', 'user.name', 'Fixture')
            pubgit(base, 'config', 'user.email', 'fixture@example.net')
            for name in ('lean-toolchain', 'lake-manifest.json'):
                (base / 'lean' / name).write_text('fixture\n')
                (runtime / name).write_text('fixture\n')
            pubgit(base, 'add', 'lean')
            pubgit(base, 'commit', '-qm', 'frozen pin')
            pin = publish._digest(pubgit(base, 'rev-parse', 'HEAD'))
            pubgit(base, 'commit', '--allow-empty', '-qm', 'new accepted head')
            accepted = publish._digest(pubgit(base, 'rev-parse', 'HEAD'))
            pubgit(base, 'checkout', '-q', '--detach', pin)
            job = candidate(pin)
            cache = work / 'verifier-objects.git'
            cache.mkdir()
            pubgit(cache, 'init', '--bare', '--quiet', '--object-format=sha1', '--template=')
            for i, head in enumerate((pin, pin, accepted)):
                pubgit(base, 'update-ref', publish.UPSTREAM_REF, head)
                attempt = root / f'attempt.{i}'
                attempt.mkdir()
                with patch.object(publish, '_git', wraps=pubgit) as staged_git:
                    verifier, tree, meta, _ = publish._prepare(work, attempt, job, publish._gap(job), runtime)
                operations = staged_git.call_args_list
                self.assertIn(call(base, 'rev-parse', '--verify', publish.UPSTREAM_REF,
                                   label='trusted accepted ref read'), operations)
                self.assertFalse(any(op.args == (tree, 'rev-parse', '--verify', publish.UPSTREAM_REF)
                                     for op in operations))
                fetches = [op for op in operations if 'fetch' in op.args]
                self.assertEqual(fetches, [] if i == 1 else [
                    call(cache, '-c', 'protocol.allow=never', '-c', 'protocol.file.allow=always',
                         'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
                         '--no-auto-maintenance', str(base), f'{publish.UPSTREAM_REF}:{publish.CACHE_REF}',
                         deadline=1800 if i == 0 else 90, label='verifier object cache local fetch'),
                ])
                self.assertEqual(verifier, pin)
                self.assertEqual(pubgit(tree, 'rev-parse', 'HEAD'), (pin + '\n').encode())
                self.assertEqual(pubgit(tree, 'rev-parse', publish.UPSTREAM_REF), (head + '\n').encode())
                self.assertEqual((meta / publish.UPSTREAM_REF).read_text(), head + '\n')
                self.assertEqual((tree / '.git/objects/info/alternates').read_text(), str(cache / 'objects') + '\n')
                self.assertEqual((tree / PATH).read_bytes(), SOURCE)
            self.assertEqual((root / 'attempt.0/checker-meta/.git' / publish.UPSTREAM_REF).read_text(), pin + '\n')
            self.assertEqual(pubgit(cache, 'for-each-ref', '--format=%(refname)'), (publish.CACHE_REF + '\n').encode())

    def test_preflight_checks_the_exact_accepted_path_and_readiness_pin(self):
        scratch = race.ROOT / '.workdir' / 'verify'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix='publication-race.') as tmp:
            root = Path(tmp)
            base = root / '.workdir' / 'proofs'
            base.mkdir(parents=True)
            for name in ('proof.sh', 'race.py', 'check.py', 'brief.py', '_upstream_controls.py'):
                shutil.copyfile(race.ROOT / name, root / name)

            def git(*args):
                return subprocess.check_output(['git', '-C', base, *args]).decode().strip()

            git('init', '-q', '--object-format=sha1', '--template=')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                'commit', '--allow-empty', '-qm', 'base')
            pin = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/upstream/main', pin)
            git('remote', 'add', 'upstream', publish.UPSTREAM)
            receipt, ready = root / 'receipt.json', root / 'ready.json'
            receipt.write_bytes(candidate(pin)['receipt'])
            ready.write_text(json.dumps(readiness(pin)))
            args = Namespace(receipt=receipt, cut=None, ref=pin, ready=None)
            with patch.object(race, 'BASE', base), patch.object(race, 'ROOT', root):
                dispatch = race.preflight(args)
                self.assertEqual(dispatch, {'gap': GAP, 'path': PATH, 'upstream': pin, 'present': False})
                args.ready = ready
                submit = race.preflight(args)
                self.assertFalse(submit['present'])
                self.assertEqual(submit['checked_base'], pin)
                work = root / '.workdir'
                job, record = candidate(pin), readiness(pin)
                stage = publish._stage(work, work / 'verify' / 'compat', create=True)
                attempt = stage / 'attempt.local'
                (attempt / 'tree').mkdir(parents=True)
                (attempt / 'checker-receipt.json').write_bytes(job['receipt'])
                publish._save_json(stage / 'publisher-ready.json', {'attempt': attempt.name, 'ready': record})
                execute = publish._exec
                preflight_calls = []

                def local_exec(argv, label, env, **options):
                    if 'preflight' in label:
                        preflight_calls.append(label)
                    if label == 'upstream preflight fetch':
                        self.assertEqual(preflight_calls, [label], 'unexpected second remote fetch')
                        return 0, (pin + '\n').encode(), b''
                    return execute(argv, label, env, **options)

                with (patch.object(publish, '_exec', side_effect=local_exec),
                      patch.object(publish, '_tool', side_effect=lambda name: Path(shutil.which(name)).resolve())):
                    checked = publish.preflight(work, job, record, stage)
                    self.assertEqual(checked, pin)
                    publish.recheck_preflight(work, job, record, stage, checked)
                    unrelated = base / 'lean/PEqualNP/Outside/L_meta_1.lean'
                    unrelated.parent.mkdir(parents=True)
                    unrelated.write_bytes(SOURCE)
                    git('add', str(unrelated))
                    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                        'commit', '-qm', 'unrelated accepted proof')
                    advanced = git('rev-parse', 'HEAD')
                    git('update-ref', publish.UPSTREAM_REF, advanced)
                    publish.recheck_preflight(work, job, record, stage, checked)
                    self.assertEqual(json.loads((stage / 'race-submit.json').read_bytes())['upstream'], advanced)

                    toolchain = base / 'lean/lean-toolchain'
                    toolchain.write_text('changed toolchain\n')
                    git('add', str(toolchain))
                    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                        'commit', '-qm', 'incompatible runtime change')
                    git('update-ref', publish.UPSTREAM_REF, git('rev-parse', 'HEAD'))
                    with self.assertRaisesRegex(publish.PublishError, 'upstream compatibility preflight'):
                        publish.recheck_preflight(work, job, record, stage, checked)
                    self.assertIn('checker/build inputs changed', (stage / 'preflight.log').read_text())
                self.assertEqual(preflight_calls, ['upstream preflight fetch'] + ['upstream compatibility preflight'] * 3)

                target = base / PATH
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(SOURCE)
                git('add', PATH)
                git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                    'commit', '-qm', 'accepted')
                args.ref = git('rev-parse', 'HEAD')
                git('update-ref', 'refs/remotes/upstream/main', args.ref)
                self.assertTrue(race.preflight(args)['present'])
            # The staging path must stop on this accepted ref, even though the
            # candidate was pinned before the other proof landed.
            exclude = base / '.git/info/exclude'
            exclude.parent.mkdir(exist_ok=True)
            exclude.write_text('/lean/.lake/\n')
            verifier = base / 'lean/.lake/build/bin/checklemma'
            verifier.parent.mkdir(parents=True)
            verifier.touch(mode=0o700)
            attempt = root / 'attempt'
            attempt.mkdir()
            with self.assertRaisesRegex(publish.Settled, args.ref):
                publish._prepare(root / '.workdir', attempt, candidate(pin), publish._gap(candidate(pin)), None)
            self.assertFalse((attempt / 'tree' / PATH).exists())

    def test_commit_uses_staged_pin_and_exact_bytes_and_is_deterministic(self):
        # No fetch, push or PR request: both repositories are fixtures on the local filesystem.
        git_path = shutil.which('git')
        assert git_path is not None
        git = Path(git_path).resolve()
        real_tool = publish._tool
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                publish, '_tool', side_effect=lambda name: git if name == 'git' else real_tool(name)):
            work = Path(tmp) / '.workdir'
            base = work / 'proofs'
            base.mkdir(parents=True)
            subprocess.run([git, '-C', base, 'init', '-q', '--object-format=sha1'], check=True)
            pubgit = publish._git
            pubgit(base, 'config', 'user.name', 'Fixture')
            pubgit(base, 'config', 'user.email', 'fixture@example.net')
            (base / '.gitattributes').write_text('*.lean text eol=lf\n')
            pubgit(base, 'add', '.gitattributes')
            pubgit(base, 'commit', '-qm', 'base')
            pin = publish._digest(pubgit(base, 'rev-parse', 'HEAD'))
            job = candidate(pin)
            job['source'] = SOURCE.replace(b'\n', b'\r\n')
            job['source_sha'] = hashlib.sha256(job['source']).hexdigest()
            ready = {**readiness(pin), 'git_blob': hashlib.sha1(b"blob %d\0" % len(job['source']) + job['source']).hexdigest()}
            stage = publish._stage(work, work / 'verify' / 'stage', create=True)
            tree = stage / 'attempt.local' / 'tree'
            tree.parent.mkdir()
            subprocess.run([git, 'clone', '-q', '--local', base, tree], check=True)
            source = tree / PATH
            source.parent.mkdir(parents=True)
            source.write_bytes(job['source'])
            publish._save_json(stage / 'publisher-ready.json', {'attempt': tree.parent.name, 'ready': ready})
            commit = publish.make_commit(work, job, ready, stage)
            self.assertEqual(publish.make_commit(work, job, ready, stage), commit)
            self.assertEqual(pubgit(base, 'show', f'{commit}:{PATH}'), job['source'])
            self.assertEqual(pubgit(base, 'rev-parse', 'HEAD').decode().strip(), pin)
            (tree / 'extra').write_text('not the assigned file')
            with self.assertRaisesRegex(publish.PublishError, 'plus one file'):
                publish.make_commit(work, job, ready, stage)


if __name__ == '__main__':
    unittest.main()
