import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_publish as publish
from test_lifecycle_publish import PATH, SOURCE, candidate

OUTSIDE = Path('lean/PEqualNP/Outside')
GUARD = '''
export const MAX_BYTES = 512 * 1024;
class Refused extends Error {}
export function importClosure(listed, read) {
  const seen = new Set();
  function visit(module) {
    if (seen.has(module)) return;
    seen.add(module);
    const source = read(module)?.toString();
    if (!source || source.includes('refuse this source')) throw new Refused('bad module');
    for (const line of source.split('\\r\\n')) {
      if (line.startsWith('import ')) visit(line.slice(7));
    }
  }
  listed.forEach(visit);
}
'''


@unittest.skipUnless(shutil.which('git') and shutil.which('node'), 'local Git and Node required')
class PinnedOutsideProjection(unittest.TestCase):
    def prepare(self, donor, import_name='PEqualNP.Outside.L_donor'):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / '.workdir'
            base, runtime, attempt = work / 'proofs', work / 'runtime', root / 'attempt'
            tools = {}
            for name in ('git', 'node'):
                executable = shutil.which(name)
                assert executable is not None
                tools[name] = Path(executable).resolve()
            probe = subprocess.run([tools['git'], '--attr-source=HEAD', '--version'], capture_output=True)
            if probe.returncode:
                self.skipTest('Git checkout attribute projection is not supported')
            (base / OUTSIDE).mkdir(parents=True)
            runtime.mkdir()
            attempt.mkdir()
            guard = base / '.github/scripts/outside-guard.mjs'
            guard.parent.mkdir(parents=True)
            guard.write_text(GUARD)
            (base / '.gitignore').write_text('/lean/.lake/\n')
            (base / '.gitattributes').write_text('lean/PEqualNP/Outside/*.lean text eol=crlf\n')
            for name in ('lean-toolchain', 'lake-manifest.json'):
                (base / 'lean' / name).write_text('fixture\n')
                (runtime / name).write_text('fixture\n')
            (base / OUTSIDE / 'L_donor.lean').write_text(donor)
            (base / OUTSIDE / 'L_leaf.lean').write_text('frozen donor leaf\n')
            (base / OUTSIDE / 'L_unrelated.lean').write_text('unrelated\n')
            exec_command = publish._exec
            projections = []

            def exec_local(argv, label, env, **kwargs):
                if label != 'pinned Outside projection':
                    return exec_command(argv, label, env, **kwargs)
                self.assertIn('--unshare-all', argv)
                self.assertIn('--clearenv', argv)
                self.assertIn('--remount-ro', argv)
                self.assertNotIn('--bind', argv)
                # Exercise the actual Node/Git projection where a fixture need
                # not have permission to create a Bubblewrap user namespace.
                command = argv[argv.index('--') + 1:]
                script = command.index('-e') + 1
                command[script] = (command[script].replace("'/guard.mjs'", json.dumps(guard.as_uri()))
                                   .replace("'/tree'", json.dumps(str(attempt / 'tree'))))
                result = exec_command(command, label, publish._git_env(), **kwargs)
                projections.append(result)
                return result

            with (patch.object(publish, '_tool', side_effect=tools.__getitem__),
                  patch.object(publish, '_exec', side_effect=exec_local)):
                git = publish._git
                git(base, 'init', '-q', '--object-format=sha1', '--template=')
                git(base, 'config', 'user.name', 'Fixture')
                git(base, 'config', 'user.email', 'fixture@example.net')
                git(base, 'add', '.')
                git(base, 'commit', '-qm', 'frozen pin')
                pin = publish._digest(git(base, 'rev-parse', 'HEAD'))
                (base / OUTSIDE / 'L_donor.lean').write_text('import PEqualNP.Outside.L_unrelated\n')
                git(base, 'commit', '-qam', 'new accepted head')
                accepted = publish._digest(git(base, 'rev-parse', 'HEAD'))
                git(base, 'update-ref', publish.UPSTREAM_REF, accepted)
                job = candidate(pin)
                receipt = json.loads(job['receipt'])
                receipt['gap']['imports'] = [import_name]
                job['receipt'] = json.dumps(receipt).encode()
                _, tree, _, _ = publish._prepare(work, attempt, job, publish._gap(job), runtime, '/fixture/bwrap')
                self.assertEqual(git(tree, 'rev-parse', 'HEAD').strip().decode(), pin)
                self.assertEqual(git(tree, 'diff', '--name-only', '-z', pin, '--'), b'')
                self.assertEqual(git(tree, 'ls-files', '--others', '--exclude-standard', '-z'), PATH.encode() + b'\0')
                self.assertEqual((tree / PATH).read_bytes(), SOURCE)
                self.assertIn(b'L_unrelated.lean', git(tree, 'ls-files', '-z', '--', OUTSIDE))
                return ({p.name: p.read_bytes() for p in (tree / OUTSIDE).iterdir()}, projections)

    def test_sparse_noncore_uses_filtered_transitive_sources_from_frozen_pin(self):
        files, (projection,) = self.prepare('import PEqualNP.Outside.L_leaf\n')
        self.assertEqual(projection[0], 0, projection[2])
        self.assertEqual(files['L_donor.lean'], b'import PEqualNP.Outside.L_leaf\r\n')
        self.assertEqual(files['L_leaf.lean'], b'frozen donor leaf\r\n')
        self.assertNotIn('L_unrelated.lean', files)

    def test_expected_guard_refusal_keeps_visited_sources_for_the_real_verdict(self):
        files, (projection,) = self.prepare('refuse this source\n')
        self.assertEqual(projection[0], 0, projection[2])
        self.assertIn('L_donor.lean', files)
        self.assertNotIn('L_leaf.lean', files)
        self.assertNotIn('L_unrelated.lean', files)

    def test_unprojectable_layout_keeps_full_pinned_checkout(self):
        files, (projection,) = self.prepare('import PEqualNP.Outside.L_leaf\n', 'PEqualNP.Unwalkable.L_donor')
        self.assertNotEqual(projection[0], 0)
        self.assertIn('L_unrelated.lean', files)
