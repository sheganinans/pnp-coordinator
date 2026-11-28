import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import opportunity_workspace as ws


class Checkout(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        self.base = self.work / 'proofs'
        self.base.mkdir()
        ws._git(self.base, 'init', '--quiet', '--object-format=sha1', '--template=')
        self.attempt = self.work / 'proof-recovery/attempts/first'
        self.attempt.mkdir(parents=True, mode=0o700)
        self.workspace = self.attempt / 'proof-workspace'
        self.runtime = self.work / 'runtime'
        self.runtime.mkdir()
        lean = self.base / 'lean'
        lean.mkdir()
        for name, data in zip(ws.PINS, self.runtime_pins()):
            (self.runtime / name).write_bytes(data)
            (lean / name).write_bytes(data)
        outside = lean / 'PEqualNP/Outside'
        outside.mkdir(parents=True)
        (outside / 'Evidence.lean').write_text('-- accepted evidence\n')
        (lean / 'Core.lean').write_text('-- pinned core\n')
        self.pin = self.commit('accepted pin')
        (lean / 'Core.lean').write_text('-- newer accepted core\n')
        self.head = self.commit('newer accepted')
        self.mirror = self.work / ws.MIRROR
        self.mirror.mkdir(parents=True)
        ws._git(self.mirror, 'init', '--bare', '--quiet', '--object-format=sha1', '--template=')
        self.fetch(self.head, ws.ACCEPTED)
        ws._git(self.base, 'config', 'remote.origin.url', 'https://private.invalid/never-visible')
        (lean / 'Core.lean').write_text('-- private core\n')
        (lean / 'Private.lean').write_text('-- private draft\n')
        self.private = self.commit('unaccepted private')

    def runtime_pins(self) -> tuple[bytes, bytes]:
        return b'leanprover/lean4:v4.36.0\n', b'{"packages":[{"name":"mathlib"}]}'

    def fetch(self, pin, ref):
        ws._git(self.mirror, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head',
                '--no-auto-maintenance', str(self.base), f'{pin}:{ref}',
                extra_env={'GIT_ALLOW_PROTOCOL': 'file'})

    def commit(self, title):
        ws._git(self.base, 'add', '.')
        ws._git(self.base, '-c', 'user.name=Example', '-c', 'user.email=example.invalid@example.invalid',
                'commit', '--quiet', '-m', title)
        return ws._ref(self.base, 'HEAD')


class Prepare(Checkout):
    def setUp(self):
        super().setUp()
        tools = self.runtime / 'elan/toolchains/leanprover--lean4---v4.36.0/bin'
        tools.mkdir(parents=True)
        for name in ('lean', 'lake', 'cadical'):
            tool = tools / name
            tool.touch(mode=0o700)
        package = self.runtime / 'packages/mathlib/.lake/build/lib/lean'
        package.mkdir(parents=True)
        (package / 'Mathlib.olean').touch()

    def test_exact_accepted_ancestor_with_offline_outside_objects(self):
        self.assertIsNone(ws.prepare(self.work, self.pin, self.attempt))
        tree = self.workspace / 'accepted'
        self.assertEqual((tree / '.git/HEAD').read_text().strip(), self.pin)
        self.assertEqual((tree / 'lean/Core.lean').read_text(), '-- pinned core\n')
        self.assertFalse((tree / 'lean/Private.lean').exists())
        self.assertFalse((tree / 'lean/PEqualNP/Outside/Evidence.lean').exists())
        self.assertFalse((tree / 'lean/.lake').exists())
        self.assertEqual(ws._git(tree, 'remote', '-v').stdout, b'')
        objects = {'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(ws._objects(self.work))}
        self.assertEqual(ws._git(tree, 'show', 'HEAD:lean/PEqualNP/Outside/Evidence.lean',
                                 extra_env=objects).stdout, b'-- accepted evidence\n')
        self.assertNotEqual(ws._git(tree, 'cat-file', '-e', self.private, check=False,
                                    extra_env=objects).returncode, 0)
        with self.assertRaisesRegex(ws.WorkspaceError, 'already exists'):
            ws.prepare(self.work, self.head, self.attempt)
        self.assertEqual((tree / '.git/HEAD').read_text().strip(), self.pin)

    def test_rejects_bad_nonaccepted_and_indirect_pins_before_workspace_creation(self):
        for pin in ('HEAD', self.pin[:12], '0' * 40, self.private):
            with self.subTest(pin=pin), self.assertRaises(ws.WorkspaceError):
                ws.prepare(self.work, pin, self.attempt)
            self.assertEqual(list(self.attempt.iterdir()), [])
        self.assertFalse((self.work / 'verifier-objects.git').exists())
        self.assertFalse((self.work / 'verifier-objects.lock').exists())
        redirect = self.attempt.with_name('symlink')
        redirect.symlink_to(self.attempt, target_is_directory=True)
        with self.assertRaisesRegex(ws.WorkspaceError, 'private proof-recovery attempt'):
            ws.prepare(self.work, self.pin, redirect)

    def test_fetched_but_not_accepted_commit_is_rejected(self):
        self.fetch(self.private, 'refs/frontier/fetched-main')
        with self.assertRaisesRegex(ws.WorkspaceError, 'not on trusted accepted'):
            ws.prepare(self.work, self.private, self.attempt)
        self.assertFalse(self.workspace.exists())

    def test_mismatched_lean_inputs_do_not_publish_a_partial_workspace(self):
        (self.runtime / 'lean-toolchain').write_text('leanprover/lean4:v4.35.0\n')
        with self.assertRaisesRegex(ws.WorkspaceError, 'does not match'):
            ws.prepare(self.work, self.pin, self.attempt)
        self.assertEqual(list(self.attempt.iterdir()), [])

    def test_rejects_a_redirected_git_objects_mirror(self):
        objects = self.mirror / 'objects'
        objects.rename(self.mirror / 'actual-objects')
        objects.symlink_to(self.base / '.git/objects', target_is_directory=True)
        with self.assertRaisesRegex(ws.WorkspaceError, 'not independent'):
            ws.prepare(self.work, self.pin, self.attempt)
        self.assertFalse(self.workspace.exists())

    def test_script_bounds_before_setup(self):
        for script in (b'', b'   ', b'echo\0oops', b'a' * (ws.SCRIPT_LIMIT + 1)):
            with self.subTest(script=script[:6]), self.assertRaisesRegex(ws.WorkspaceError, 'invalid'):
                ws.shell(self.work, self.attempt, script)


class Capture(unittest.TestCase):
    def test_output_and_wall_clock_limits_kill_output_producers(self):
        cwd = Path.cwd()
        status, out, problem = ws._capture(
            [sys.executable, '-c', 'import os; os.write(1, b"x" * 1000000)'], (), cwd, time.monotonic() + 5)
        self.assertEqual((status, len(out), problem), (125, ws.OUTPUT_LIMIT, 'output limit reached'))
        status, out, problem = ws._capture(
            [sys.executable, '-c', 'import time; time.sleep(60)'], (), cwd, time.monotonic() + 0.1)
        self.assertEqual((status, out, problem), (124, b'', 'wall-clock limit reached'))


_LIVE = os.environ.get('PNP_TEST_PROOF_RUNTIME')


@unittest.skipUnless(_LIVE, 'set PNP_TEST_PROOF_RUNTIME to the provisioned coordinator .workdir')
class NativeSandbox(Checkout):
    """Real Bubblewrap, systemd and Lean; accepted Git/cache/attempt writes are fixture-only."""

    def runtime_pins(self) -> tuple[bytes, bytes]:
        runtime = Path(_LIVE or '').resolve(strict=True) / 'runtime'
        toolchain, manifest = ws.PINS
        return (runtime / toolchain).read_bytes(), (runtime / manifest).read_bytes()

    def setUp(self):
        super().setUp()
        live = Path(_LIVE or '').resolve(strict=True)
        (self.work / 'lifecycle-bwrap').symlink_to(live / 'lifecycle-bwrap', target_is_directory=True)
        (self.work / 'search-tools/nix-21a67dc47014').mkdir(parents=True)
        (self.work / 'search-tools/nix-21a67dc47014/bin').symlink_to(
            live / 'search-tools/nix-21a67dc47014/bin', target_is_directory=True)
        runtime = ws._runtime
        patcher = patch.object(ws, '_runtime', side_effect=lambda _work, tree: runtime(live, tree))
        patcher.start()
        self.addCleanup(patcher.stop)
        ws.prepare(self.work, self.pin, self.attempt)
        (self.attempt / 'sessions').mkdir()
        (self.attempt / 'sessions/token').write_text('private session token')
        (self.work / 'host-token').write_text('private bridge token')

    def run_script(self, text):
        return ws.shell(self.work, self.attempt, text.encode())

    def test_checks_lean_python_git_and_solvers_without_host_access(self):
        code, report = self.run_script(f'''set -eu
        test "$PWD" = /scratch/hypothesis
        test "$HOME" = /scratch/home
        test ! -e /home
        test ! -e /run
        test ! -e '{self.work}/host-token'
        test ! -e '{self.attempt}/sessions/token'
        test "$(git -C /accepted rev-parse HEAD)" = '{self.pin}'
        test -z "$(git -C /accepted remote)"
        git -C /accepted show HEAD:lean/PEqualNP/Outside/Evidence.lean | grep -q 'accepted evidence'
        if printf invalid > /accepted/lean/Core.lean; then exit 10; fi
        if printf invalid > /packages/mathlib/not-writable; then exit 11; fi
        if printf invalid > /toolchain/not-writable; then exit 12; fi
        test -s "$PNP_MATHLIB_SOURCE/Mathlib.lean"
        test -s "$PNP_MATHLIB_SOURCE/Mathlib/Data/Nat/Basic.lean"
        test ! -e "$PNP_MATHLIB_SOURCE/.git"
        test ! -e "$PNP_MATHLIB_SOURCE/lake-manifest.json"
        if printf invalid > "$PNP_MATHLIB_SOURCE/Mathlib/not-writable"; then exit 13; fi
        python - <<'PY'
import errno, socket, os
assert 'GITHUB_TOKEN' not in os.environ and 'SSH_AUTH_SOCK' not in os.environ
for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_VSOCK):
    try:
        socket.socket(family)
    except OSError as exc:
        assert exc.errno == errno.EPERM, exc
    else:
        raise AssertionError(family)
PY
        d=$(mktemp -d "$TMPDIR/lean-check.XXXXXXXX")
        printf 'import Mathlib.Data.Nat.Basic\nexample : (2 : Nat) + 2 = 4 := rfl\n' > "$d/Hypothesis.lean"
        (cd "$d" && lean -o Hypothesis.olean Hypothesis.lean)
        test -s "$d/Hypothesis.olean"
        cp "$d/Hypothesis.lean" .
        printf '(check-sat)\n' | z3 -in | grep -qx sat
        cadical --version
        printf 'remember\n' > first.txt
        python -c 'import os,time; os.setsid(); time.sleep(30); open("late.txt","w").close()' &
        printf 'OBSERVED: independent checks passed\n'
        ''')
        self.assertEqual(code, 0, report)
        self.assertIn('OBSERVED: independent checks passed', report.splitlines())
        code, report = self.run_script('set -eu; test "$(cat first.txt)" = remember; test -e Hypothesis.lean; test ! -e late.txt')
        self.assertEqual(code, 0, report)
        self.assertEqual((self.base / 'lean/Core.lean').read_text(), '-- private core\n')
        another = self.attempt.with_name('other')
        another.mkdir(mode=0o700)
        ws.prepare(self.work, self.pin, another)
        code, report = ws.shell(self.work, another, b'test ! -e first.txt')
        self.assertEqual(code, 0, report)

    def test_nonzero_exit_and_noisy_and_detached_commands(self):
        self.assertEqual(self.run_script("printf 'not a successful check\\n'; exit 7")[0], 7)
        status, report = self.run_script("python -c 'print(\"x\" * 100000)'")
        self.assertEqual(status, 125, report)
        self.assertIn('output limit reached', report)
        start = time.monotonic()
        with patch.object(ws, 'WALL_SECONDS', 3):
            status, report = self.run_script("python -c 'import os,time; os.setsid(); time.sleep(120)' & wait")
        self.assertEqual(status, 124, report)
        self.assertLess(time.monotonic() - start, 10)


if __name__ == '__main__':
    unittest.main()
