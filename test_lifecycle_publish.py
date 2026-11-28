from argparse import Namespace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import call, patch

import lifecycle_publish as publish
import race
from proof_modes import value_candidate, value_number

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


def value_job(value=3):
    job = candidate()
    receipt = json.loads(job['receipt'])
    receipt['gap'] = {'id': GAP, 'kind': 'value', 'value_holes': 2, 'value_max': 9, 'imports': [],
                      'file_form': 'lean/PEqualNP/Outside/V_meta_999999999__k<k>.lean',
                      'template': '(@@VALUE@@ : ℕ) =\n  @@VALUE@@'}
    return {**job, 'receipt': json.dumps(receipt).encode(), 'value': value}


def cut_job(number=7):
    job = candidate()
    receipt = json.loads(job['receipt'])
    receipt['lease']['terms'] = {'kind': 'cut'}
    return {**job, 'receipt': json.dumps(receipt).encode(), 'cut': number}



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

    def test_receipt_projection_drops_all_nonchecker_metadata(self):
        self.assertEqual(publish._gap(candidate()), {'id': GAP, 'module': MODULE, 'file': PATH, 'kind': 'check',
                                                     'statement': STATEMENT, 'imports': []})
        with self.assertRaises(publish.PublishError):
            publish._ready(candidate(), {**readiness(), 'git_blob': COMMIT})
        with self.assertRaises(publish.PublishError):
            publish._ready(candidate(), {**readiness(), 'unexpected': 'not part of the checker result'})

    def test_value_uses_canonical_path_and_instantiated_statement_hash(self):
        job = value_job()
        path, statement = value_candidate(json.loads(job['receipt'])['gap'], job['value'])
        self.assertEqual((path, statement), ('lean/PEqualNP/Outside/V_meta_999999999__k3.lean', '(3 : ℕ) =\n  3'))
        ready = {**readiness(), 'path': path, 'statement_sha256': hashlib.sha256(statement.encode()).hexdigest()}
        publish._ready(job, ready)
        with self.assertRaisesRegex(publish.PublishError, 'frozen assignment'):
            publish._ready({**job, 'value': 4}, ready)
        with self.assertRaisesRegex(publish.PublishError, 'frozen assignment'):
            publish._ready(job, {**ready, 'mode': 'value'})

    def test_malformed_and_injected_value_templates_are_not_selectable(self):
        gap = json.loads(value_job()['receipt'])['gap']
        for changes in (
            {'value_max': True}, {'value_holes': 1}, {'file_form': '../V_fake__k<k>.lean'},
            {'statement': 'True'}, {'template': '(@@VALUE@@: ℕ) = @@VALUE@@'},
            {'template': gap['template'] + '\n#eval IO.println 1'},
            {'template': gap['template'] + '\n∧ (@@BAD@@ = 1)'},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                value_candidate({**gap, **changes}, 3)
        for text in ('03', '+3', '９', '10000', '-1'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                value_number(text)

    def test_cut_requires_exact_lease_permission_and_full_kernel_marker(self):
        with self.assertRaisesRegex(publish.PublishError, 'action selectors'):
            publish._candidate({**candidate(), 'cut': 7})  # A posted flag is not a cut lease.
        job = cut_job()
        ready = {**readiness(), 'path': 'lean/PEqualNP/Outside/R_meta_999999999_7.lean', 'mode': 'reduce'}
        for validation in (None, 'pinned-build'):
            with self.subTest(validation=validation), self.assertRaisesRegex(publish.PublishError, 'validation'):
                publish._ready(job, {**ready, 'validation': validation})
        publish._ready(job, {**ready, 'validation': 'full-kernel'})
        receipt = json.loads(candidate()['receipt'])
        receipt['gap']['shard_spec'] = 'one assigned search range'
        receipt.update(shard=0, shards=2)
        search = {**candidate(), 'receipt': json.dumps(receipt).encode()}
        with self.assertRaisesRegex(publish.PublishError, 'validation'):
            publish._ready(search, {**readiness(), 'validation': 'pinned-build'})
        publish._ready(search, {**readiness(), 'validation': 'full-kernel'})

    def test_full_mode_mounts_warm_trusted_verifier_read_only(self):
        work = self.work()
        base = work / 'proofs'
        (base / '.git').mkdir(parents=True)
        build = base / 'lean/.lake/build'
        verifier = build / 'bin/checklemma'
        verifier.parent.mkdir(parents=True)
        verifier.touch(mode=0o700)
        runtime = work / 'runtime'
        tree, meta, receipt, backing = (work / name for name in ('tree', 'meta', 'receipt', 'backing'))
        with (patch.object(publish, 'STORE', Path('/')),
              patch.object(publish, '_tool', return_value=Path(sys.executable)),
              patch.object(publish, '_git', return_value=f'{Path(sys.executable).resolve().parent}\n'.encode())):
            argv = publish._sandbox(work, 'bwrap', runtime, tree, meta, receipt, backing,
                                    full_check=True, selectors=['--cut', '7'])
        i = argv.index(build)
        self.assertEqual(argv[i - 1:i + 2], ['--ro-bind', build, build])
        self.assertEqual(argv[-2:], ['--cut', '7'])
        self.assertNotIn('--build-only', argv)

    def test_isolated_checker_rejects_verifier_as_candidate_tree(self):
        root = self.work()
        for name in ('check.py', 'brief.py', 'proof_modes.py', 'proof.sh'):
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
            command.return_value = [sys.executable, '-c', 'raise SystemExit(124)']
            with patch.object(publish, 'CHECK_TIMEOUT', 10):
                with self.assertRaisesRegex(publish.PublishError, r'exit 124') as result:
                    publish.verify(work, candidate(), stage)
            self.assertNotIsInstance(result.exception, publish.CheckTimedOut)

    @patch.object(publish, '_gh_request')
    def test_actor_is_checked_with_authenticated_user_route(self, gh):
        gh.return_value = {'login': publish.OWNER}
        publish.confirm_actor()
        gh.assert_called_once_with('GET', 'user')
        gh.return_value = {'login': 'unrelated'}
        with self.assertRaisesRegex(publish.PublishError, 'fixed publication owner'):
            publish.confirm_actor()

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    def test_unconfirmed_push_reads_only_exact_ref_and_never_retries(self, ssh, _assert_commit):
        work = self.work()
        ref = f'refs/heads/{BRANCH}'
        absent = (2, b'', b'')
        ssh.side_effect = [absent, (124, b'', b'private transport diagnostic'), absent]
        with self.assertRaisesRegex(publish.PublishError, 'no retry attempted') as exc:
            publish.push(work, candidate(), COMMIT)
        self.assertNotIn('private transport diagnostic', str(exc.exception))
        read = call(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH, ref, deadline=publish.GH_TIMEOUT)
        write = call(work, '-c', 'push.negotiate=true', 'push', '--no-verify', '--no-follow-tags', publish.FORK_SSH,
                     f'{COMMIT}:{ref}', deadline=publish.GIT_FETCH)
        self.assertEqual(ssh.call_args_list, [read, write, read])

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    def test_push_timeout_can_be_reconciled_but_wrong_existing_ref_blocks(self, ssh, _assert_commit):
        work = self.work()
        ref = f'refs/heads/{BRANCH}'
        ssh.side_effect = [(2, b'', b''), (124, b'', b''), (0, f'{COMMIT}\t{ref}\n'.encode(), b'')]
        publish.push(work, candidate(), COMMIT)
        self.assertEqual(ssh.call_count, 3)
        ssh.reset_mock(side_effect=True)
        ssh.return_value = (0, f'{MERGE}\t{ref}\n'.encode(), b'')
        with self.assertRaisesRegex(publish.PublishError, 'ref differs'):
            publish.push(work, candidate(), COMMIT)
        ssh.assert_called_once_with(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH,
                                    ref, deadline=publish.GH_TIMEOUT)

    @patch.object(publish, '_assert_commit')
    @patch.object(publish, '_ssh_git')
    def test_stop_after_exact_ref_read_prevents_fork_write(self, ssh, _assert_commit):
        work = self.work()
        ssh.return_value = (2, b'', b'')
        stopped = publish.desk.upstream.Accepted(PIN, True)
        with (patch.object(publish.desk.upstream, 'accepted', return_value=stopped),
              self.assertRaises(publish.desk._UpstreamStopped)):
            publish.push(work, candidate(), COMMIT)
        ssh.assert_called_once_with(work, 'ls-remote', '--exit-code', '--refs', publish.FORK_SSH,
                                    f'refs/heads/{BRANCH}', deadline=publish.GH_TIMEOUT)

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

    @patch.object(publish, '_gh')
    def test_explicit_unleased_branch_and_body_never_identify_a_lease(self, gh):
        job = {**candidate(), 'unleased': True}
        response = pull_request(body=None)
        response['head']['ref'] = BRANCH + '-unleased'
        gh.return_value = response
        self.assertEqual(publish.create_pr(None, job, COMMIT), 17)
        gh.assert_called_once_with('POST', 'pulls', ('title', GAP), ('head', f'{publish.OWNER}:{BRANCH}-unleased'),
                                   ('base', 'main'), ('body', ''))
        response['body'] = f'Lease: {LEASE}\n'
        with self.assertRaisesRegex(publish.PublishError, 'Lease line'):
            publish._pr_identity(response, job, COMMIT)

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


@unittest.skipUnless(shutil.which('git'), 'local Git required')
class LocalCommit(unittest.TestCase):
    def test_preflight_checks_the_exact_accepted_path_and_readiness_pin(self):
        scratch = race.ROOT / '.workdir' / 'verify'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix='publication-race.') as tmp:
            root = Path(tmp)
            base = root / '.workdir' / 'proofs'
            base.mkdir(parents=True)
            shutil.copyfile(race.ROOT / 'proof.sh', root / 'proof.sh')

            def git(*args):
                return subprocess.check_output(['git', '-C', base, *args]).decode().strip()

            git('init', '-q', '--object-format=sha1', '--template=')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                'commit', '--allow-empty', '-qm', 'base')
            pin = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/upstream/main', pin)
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

                target = base / PATH
                target.parent.mkdir(parents=True)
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

    def test_current_main_distinguishes_cut_collision_from_parent_settlement(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def git(*args):
                return subprocess.check_output(['git', '-C', base, '-c', 'user.name=Fixture',
                                                '-c', 'user.email=fixture@example.net', *args]).decode().strip()

            git('init', '-q', '--object-format=sha1')
            cut = cut_job()
            gap = json.loads(cut['receipt'])['gap']
            path = publish._candidate(cut)[1]
            collision = base / path
            collision.parent.mkdir(parents=True)
            collision.write_bytes(b'accepted cut\n')
            git('add', path)
            git('commit', '-qm', 'accepted cut')
            self.assertEqual(race.path_status(gap, base, git('rev-parse', 'HEAD'), path, cut=True), (None, True))

            parent = base / PATH
            parent.write_bytes(SOURCE)
            other = base / value_candidate(json.loads(value_job()['receipt'])['gap'], 5)[0]
            other.write_bytes(b'accepted value\n')
            git('add', PATH, str(other))
            git('commit', '-qm', 'accepted parent and value')
            pin = git('rev-parse', 'HEAD')
            self.assertEqual(race.path_status(gap, base, pin, path, cut=True), (PATH, False))
            value_gap = json.loads(value_job()['receipt'])['gap']
            self.assertEqual(race.path_status(value_gap, base, pin, value_candidate(value_gap, 3)[0]),
                             (str(other.relative_to(base)), False))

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
