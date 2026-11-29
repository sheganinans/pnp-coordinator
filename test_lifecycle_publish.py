from argparse import Namespace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from textwrap import dedent
import sys
import time
import unittest
from unittest.mock import call, patch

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

    def test_readiness_accepts_kernel_validation_only_when_bound_to_the_job(self):
        ready = {**readiness(), 'validation': 'pinned-kernel'}
        publish._ready(candidate(), ready, PIN)
        for field, value in (('validation', 'fixture'), ('base', COMMIT), ('verifier', COMMIT),
                             ('mode', 'refute'), ('statement_sha256', '0' * 64), ('git_blob', COMMIT)):
            with self.subTest(field=field), self.assertRaises(publish.PublishError):
                publish._ready(candidate(), {**ready, field: value}, PIN)

    def test_kernel_replay_projects_only_module_data_and_keeps_trusted_defs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upper, backing = root / 'upper', root / 'backing'
            module = Path(MODULE.replace('.', '/') + '.olean')
            out = upper / 'lib/lean' / module
            out.parent.mkdir(parents=True)
            out.write_bytes(b'compiled')
            out.with_suffix('.olean.private').write_bytes(b'companion')
            out.with_suffix('.trace').write_bytes(b'build metadata')
            (out.parent.parent / 'Defs.olean').write_bytes(b'candidate replacement')
            (out.parent.parent.parent / 'Mathlib.olean').write_bytes(b'candidate replacement')
            trusted = backing / 'lib/lean/PEqualNP/Defs.olean'
            trusted.parent.mkdir(parents=True)
            trusted.write_bytes(b'trusted')

            publish._replay_artifacts(upper, backing, MODULE)

            selected = backing / 'lib/lean' / module
            self.assertTrue(selected.samefile(out))
            self.assertEqual(selected.with_suffix('.olean.private').read_bytes(), b'companion')
            self.assertFalse(selected.with_suffix('.trace').exists())
            self.assertFalse((backing / 'lib/lean/Mathlib.olean').exists())
            self.assertEqual(trusted.read_bytes(), b'trusted')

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
            command.return_value = [sys.executable, '-c', 'raise SystemExit(124)']
            with patch.object(publish, 'CHECK_TIMEOUT', 10):
                with self.assertRaisesRegex(publish.PublishError, r'exit 124') as result:
                    publish.verify(work, candidate(), stage)
            self.assertNotIsInstance(result.exception, publish.CheckTimedOut)

    def test_budget_resource_fault_wins_over_checker_output_and_preserves_attempt(self):
        work = self.work()
        (work / 'proofs/.git').mkdir(parents=True)
        stage = work / 'verify' / 'memory'
        sandbox = ['not-a-real-sandbox']
        metrics = {'outcome': 'oom', 'memory_peak_bytes': 123456789, 'memory_swap_peak_bytes': 0,
                   'memory_events': {'oom': 1, 'oom_kill': 1}, 'elapsed_seconds': 2.375}
        before = time.monotonic()

        def killed(budget_work, argv, *, kind, report, deadline, cwd, env, stdin, stdout, stderr):
            self.assertEqual((budget_work, argv, kind, env, stdin),
                             (work, sandbox, 'trusted', {}, subprocess.DEVNULL))
            self.assertEqual(report, cwd / 'memory.json')
            self.assertEqual(cwd.parent, stage)
            self.assertGreaterEqual(deadline, before + 900)
            self.assertLessEqual(deadline, time.monotonic() + 900)
            report.write_text(json.dumps(metrics))
            stdout.write(b'x' * 8193)
            stderr.write(b'x' * publish.LOG_LIMIT + b'\nREJECTED (does-not-compile): fake verdict\n')
            raise publish.lean_budget.ResourceFault('build was OOM killed')

        with (patch.object(publish, '_sandbox_runtime', return_value=(None, None)),
              patch.object(publish, '_prepare', return_value=(PIN, None, None, None)),
              patch.object(publish, '_sandbox', return_value=sandbox),
              patch.object(publish.lean_budget, 'enabled', return_value=True),
              patch.object(publish.lean_budget, 'run', side_effect=killed)):
            with self.assertRaisesRegex(publish.CheckResourceFault, 'no verdict'):
                publish.verify(work, candidate(), stage)

        attempt, = stage.glob('attempt.*')
        self.assertEqual(json.loads((attempt / 'memory.json').read_text()), metrics)
        log = (stage / 'check.log').read_text()
        self.assertEqual((attempt / 'check.log').read_text(), log)
        self.assertTrue(log.startswith('[earlier diagnostic omitted]\n'))
        self.assertIn('fake verdict', log)
        self.assertIn('exhausted its memory budget', log)
        self.assertFalse((stage / 'publisher-ready.json').exists())

    def test_budget_timeout_is_distinct_from_child_exit_and_invalid_policy_never_runs(self):
        work = self.work()
        budget = (work, work / 'memory.json')
        argv = ['not-a-real-checker']
        with (patch.object(publish.lean_budget, 'enabled', return_value=True) as enabled,
              patch.object(publish.lean_budget, 'run', side_effect=[None, 124]) as run,
              patch.object(publish.subprocess, 'Popen') as unbounded):
            timeout = publish._exec(argv, 'checker', {}, deadline=1, timeout_code=None, budget=budget)
            child_exit = publish._exec(argv, 'checker', {}, deadline=1, timeout_code=None, budget=budget)
            self.assertEqual(timeout, (None, b'', b'\nchecker: timed out after 1s\n'))
            self.assertEqual(child_exit, (124, b'', b''))
            enabled.side_effect = publish.lean_budget.BudgetError('invalid policy')
            with self.assertRaisesRegex(publish.PublishError, 'Lean build budget'):
                publish._exec(argv, 'checker', {}, deadline=1, timeout_code=None, budget=budget)
            self.assertEqual(run.call_count, 2)
            unbounded.assert_not_called()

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
    @unittest.skipUnless(all(shutil.which(tool) for tool in ('bash', 'flock', 'python3')),
                         'proof.sh diagnostic tools required')
    def test_proof_sh_diagnostics_opt_in_and_keep_verifier_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / '.workdir'
            base = work / 'proofs'
            runtime = work / 'runtime'
            lean = base / 'lean'
            lean.mkdir(parents=True)
            subprocess.run(['git', 'init', '-q', '--template=', base], check=True)
            shutil.copyfile(race.ROOT / 'proof.sh', root / 'proof.sh')
            for pin in ('lean-toolchain', 'lake-manifest.json'):
                (lean / pin).write_text('pinned\n')
            elan = runtime / 'elan' / 'bin'
            elan.mkdir(parents=True)
            for pin in ('lean-toolchain', 'lake-manifest.json'):
                shutil.copyfile(lean / pin, runtime / pin)
            lake = elan / 'lake'
            lake.touch(mode=0o700)
            mathlib = runtime / 'packages/mathlib/.lake/build/lib/lean'
            mathlib.mkdir(parents=True)
            (mathlib / 'Mathlib.olean').touch()
            tools = base / 'tools'
            tools.mkdir()
            build = tools / 'build.sh'
            build.write_text('#!/usr/bin/env bash\nprintf "build:%s\\n" "$@"\n')
            build.chmod(0o700)
            # Replace the backend, not the shell dispatch being tested.
            (root / 'lean_budget.py').write_text(dedent('''\
                import fcntl
                import json
                import os
                from pathlib import Path
                import sys

                work = Path(sys.argv[2])
                assert os.fstat(9).st_ino == (work / 'verifier.lock').stat().st_ino
                with (work / 'verifier.lock').open('ab') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        raise AssertionError('verifier lock was not held')
                print(json.dumps([sys.argv[1:], os.getcwd(), os.environ.get('PEQUALNP_REPO_ROOT')]))
                raise SystemExit(137)
                '''))

            def proof(*args):
                return subprocess.run(['bash', root / 'proof.sh', *args], cwd=root,
                                      env={'PATH': os.environ['PATH'], 'PNP_TREE': str(base)},
                                      capture_output=True, text=True, timeout=10)

            legacy = proof('build', '+Example')
            self.assertEqual((legacy.returncode, legacy.stdout), (0, 'build:+Example\n'), legacy.stderr)
            (work / 'lean-resources.json').touch()
            attach = proof('attach')
            self.assertEqual(attach.returncode, 0, attach.stderr)
            prefix = ['--work', str(work), '--kind', 'diagnostic', '--']
            result = proof('build', '+Example')
            self.assertEqual(result.returncode, 137, result.stderr)
            self.assertEqual(json.loads(result.stdout), [prefix + [str(build), '+Example'], str(lean), None])

            source, statement = root / 'candidate.lean', root / 'statement.txt'
            source.touch()
            statement.touch()
            result = proof('check', source.name, statement.name, 'check')
            self.assertEqual(result.returncode, 137, result.stderr)
            command = ['node', str(tools / 'check-lean.mjs'), str(source), str(statement), 'check']
            self.assertEqual(json.loads(result.stdout), [prefix + command, str(root), str(base)])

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
