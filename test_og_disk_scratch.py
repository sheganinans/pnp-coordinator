import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from og_runtime import isolate


class DiskScratchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = self.root / 'nix' / 'store'
        system_bin = store / 'fixture-system' / 'bin'
        system_bin.mkdir(parents=True)
        self.enterContext(patch.object(isolate, '_STORE', store))
        self.enterContext(patch.object(isolate, '_SYSTEM_BIN', system_bin))

        self.options = {}
        for name in ('bwrap', 'omp', 'python'):
            executable = system_bin / name
            executable.touch()
            executable.chmod(0o700)
            self.options[name] = executable
        for name in ('workspace', 'ipc', 'closure', 'profile'):
            directory = self.root / name
            directory.mkdir()
            self.options[name] = directory
        self.work = self.options['workspace']
        self.scratch = self.work / '.tmp'
        (self.options['profile'] / 'config.yml').write_text(json.dumps({
            'auth': {'broker': {'url': 'http://127.0.0.1:1', 'token': 'fixture'}},
        }), encoding='utf-8')
        self.options.update(model='fixture', thinking='low', service_tier='fixture')

        # Neither host DNS nor a system CA bundle is needed to exercise command().
        host_files = {
            '/etc/resolv.conf': self.root / 'resolv.conf',
            '/etc/ssl/certs/ca-certificates.crt': self.root / 'ca-certificates.crt',
        }
        for path in host_files.values():
            path.touch()
        path_factory = self.enterContext(patch.object(
            isolate, 'Path', side_effect=lambda value: host_files.get(str(value), Path(value)),
        ))
        path_factory.home.return_value = self.root / 'owner-home'

    def scratch_source(self, argv, inherited):
        # Exercise the exact directory source bubblewrap would get, without running it.
        options = argv[:argv.index('--')]
        self.assertNotIn(('--tmpfs', '/tmp'), zip(options, options[1:]))
        for option, source, dest in zip(options, options[1:], options[2:]):
            if option == '--bind' and dest == '/tmp':
                source = Path(source)
                self.assertIn(int(source.name), inherited)
                return source
        self.fail('no writable directory bind for /tmp')

    def test_scratch_survives_recreating_and_resuming_command(self):
        with isolate.command(**self.options) as (argv, inherited):
            source = self.scratch_source(argv, inherited)
            (source / 'scratch.dat').write_bytes(b'first launch')
        self.assertEqual((self.scratch / 'scratch.dat').read_bytes(), b'first launch')

        with isolate.command(**self.options) as (argv, inherited):
            source = self.scratch_source(argv, inherited)
            self.assertEqual((source / 'scratch.dat').read_bytes(), b'first launch')
            (source / 'scratch.dat').write_bytes(b'recreated launch')

        session = self.work / 'sessions' / 'retained.jsonl'
        session.write_text('{}\n', encoding='utf-8')
        with isolate.command(**self.options, restore=session.name) as (argv, inherited):
            source = self.scratch_source(argv, inherited)
            self.assertEqual((source / 'scratch.dat').read_bytes(), b'recreated launch')
            (source / 'scratch.dat').write_bytes(b'resumed launch')
        self.assertEqual((self.scratch / 'scratch.dat').read_bytes(), b'resumed launch')

    def test_replacing_scratch_path_cannot_redirect_pinned_source(self):
        unrelated = self.root / 'unrelated'
        unrelated.mkdir()
        (unrelated / 'scratch.dat').write_bytes(b'host data')
        original = self.work / 'original-scratch'
        with isolate.command(**self.options) as (argv, inherited):
            (self.scratch / 'scratch.dat').write_bytes(b'worker data')
            self.scratch.rename(original)
            self.scratch.symlink_to(unrelated, target_is_directory=True)

            source = self.scratch_source(argv, inherited)
            self.assertEqual((source / 'scratch.dat').read_bytes(), b'worker data')
            (source / 'scratch.dat').write_bytes(b'worker update')

        self.assertEqual((original / 'scratch.dat').read_bytes(), b'worker update')
        self.assertEqual((unrelated / 'scratch.dat').read_bytes(), b'host data')

    def test_preexisting_scratch_symlink_is_rejected_without_touching_target(self):
        unrelated = self.root / 'unrelated'
        unrelated.mkdir()
        unrelated.chmod(0o755)
        sentinel = unrelated / 'sentinel'
        sentinel.write_bytes(b'host data')
        original_mode = unrelated.stat().st_mode
        self.scratch.symlink_to(unrelated, target_is_directory=True)

        with self.assertRaises((OSError, ValueError)):
            with isolate.command(**self.options):
                self.fail('command accepted a pre-existing scratch symlink')

        self.assertEqual(self.scratch.readlink(), unrelated)
        self.assertEqual(unrelated.stat().st_mode, original_mode)
        self.assertEqual(set(unrelated.iterdir()), {sentinel})
        self.assertEqual(sentinel.read_bytes(), b'host data')
