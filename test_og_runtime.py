import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Event
import time
import unittest
from unittest.mock import patch
import zipfile

from og_runtime.client import OgClient
from og_runtime.generations import GenerationStore


_VERSION = '2.3.32'
_AGENT = 'test-agent'
_TASK = 'a' * 64
_UNTIL = 2_000_000_000_000


def _pyz(path, code, version=_VERSION):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(zipfile.ZipInfo('opengoat/core.py'), f'VERSION = {version!r}\n')
        archive.writestr(zipfile.ZipInfo('__main__.py'), dedent(code))
    return path


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def client(self, pyz, **options):
        return OgClient(pyz, self.root / 'shared og home', self.root / 'raw', **options)


class GenerationStoreTests(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        self.store = GenerationStore(self.root / 'generations')

    def register(self, path, *, version=_VERSION, sha256=None, argv=(), settings=None):
        return self.store.register(
            python=sys.executable, ogzip=path, version=version,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest() if sha256 is None else sha256,
            worker_argv=argv, model_settings={} if settings is None else settings,
        )

    def test_registration_keeps_immutable_archive_and_settings(self):
        source = _pyz(self.root / 'source.pyz', '')
        original = source.read_bytes()
        argv = ['worker', '{model}']
        settings = {'model': 'fixture', 'options': ['one']}
        generation = self.register(source, argv=argv, settings=settings)
        self.assertEqual(self.register(source, argv=argv, settings=settings), generation)
        self.assertIsNone(self.store.active())

        source.write_bytes(b'replaced download')
        argv.append('changed')
        settings['options'].append('changed')
        generation.model_settings['options'].append('changed')

        durable = GenerationStore(self.store.root).get(generation.id)
        self.assertEqual(durable.ogzip.read_bytes(), original)
        self.assertEqual(durable.sha256, hashlib.sha256(original).hexdigest())
        self.assertEqual(durable.version, _VERSION)
        self.assertEqual(durable.worker_argv, ('worker', '{model}'))
        self.assertEqual(durable.model_settings, {'model': 'fixture', 'options': ['one']})
        self.assertEqual(generation.model_settings, durable.model_settings)

    def test_registration_rejects_checksum_and_version_mismatches(self):
        source = _pyz(self.root / 'source.pyz', '')
        with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
            self.register(source, sha256='0' * 64)
        with self.assertRaisesRegex(ValueError, 'version mismatch'):
            self.register(source, version='2.3.33')

    def test_activation_rejects_a_corrupted_registered_archive(self):
        generation = self.register(_pyz(self.root / 'source.pyz', ''))
        generation.ogzip.chmod(0o600)
        generation.ogzip.write_bytes(b'corrupted archive')
        with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
            self.store.activate(generation.id)
        self.assertIsNone(self.store.active())

    def test_promotion_during_admission_and_rollback_preserve_consumer_pins(self):
        def release(version, event):
            take = {'ok': True, 'verb': 'take', 'cause': 'pnp', 'task': _TASK,
                    'lease': {'until': _UNTIL}, 'pack': {}, 'file': 'draft', 'closure_dir': 'closure'}
            drop = {'ok': True, 'verb': 'drop', 'cause': 'pnp', 'task': _TASK, 'event': event}
            return self.register(_pyz(self.root / f'{version}.pyz', f'''
                import json
                import sys

                verb, task, *_ = sys.argv[6:]
                assert task == {_TASK!r}
                print(json.dumps({{'take': {take!r}, 'drop': {drop!r}}}[verb]))
            ''', version), version=version)

        old_event, new_event = 'b' * 64, 'c' * 64
        old = release(_VERSION, old_event)
        self.store.activate(old.id)
        new = release('2.3.33', new_event)

        def take(generation):
            result = self.client(generation.ogzip, python=generation.python).run(
                _AGENT, ('take', _TASK), timeout=10,
            )
            self.assertIsNone(result.failure)
            if result.payload is None:
                self.fail('fake release did not return a task')
            return result.payload['task']

        selected = self.store.active()
        if selected is None:
            self.fail('registration must not clear the active generation')
        self.assertEqual(selected, old)
        first_task = take(selected)
        # Promotion lands between selecting the admission client and committing its binding.
        promoted = self.store.activate(new.id)
        self.assertEqual(self.store.bind('admission-1', _AGENT, generation_id=selected.id), old)
        second_task = take(promoted)
        self.assertEqual(first_task, second_task)
        self.assertEqual(self.store.bind('admission-2', _AGENT), new)
        with self.assertRaises(ValueError):
            self.store.bind('admission-1', _AGENT, generation_id=new.id)

        self.store.rollback(old.id)
        reopened = GenerationStore(self.store.root)
        self.assertEqual(reopened.active(), old)
        self.assertEqual(reopened.bind('admission-3', _AGENT), old)
        for admission, task, expected, event in (
            ('admission-1', first_task, old, old_event),
            ('admission-2', second_task, new, new_event),
        ):
            with self.subTest(admission=admission):
                self.assertEqual(reopened.binding(admission), expected)
                pinned = reopened.binding(admission, _AGENT)
                if pinned is None:
                    self.fail('admitted agent lost its release binding')
                self.assertEqual(pinned, expected)
                result = self.client(pinned.ogzip, python=pinned.python).run(
                    _AGENT, ('drop', task, '--why', 'files-missing'), timeout=10,
                )
                self.assertIsNone(result.failure)
                self.assertEqual(result.payload, {
                    'ok': True, 'verb': 'drop', 'cause': 'pnp', 'task': task, 'event': event,
                })


class OgClientTests(RuntimeTestCase):
    def response(self, payload, *, stderr=b'', returncode=0, **options):
        stdout = json.dumps(payload).encode() + b'\n'
        path = _pyz(self.root / 'fake og.pyz', f'''
            import sys

            sys.stdout.buffer.write({stdout!r})
            sys.stderr.buffer.write({stderr!r})
            sys.exit({returncode})
        ''')
        return self.client(path, **options)

    def test_keeps_full_raw_output_with_bounded_previews(self):
        payload = {'ok': True, 'verb': 'status', 'takes': [], 'recent': [], 'detail': 'x' * 4096}
        stderr = b'warning head\n' + b'\xff' * 4096 + b'\nwarning tail\n'
        limit = 64
        result = self.response(payload, stderr=stderr, preview_bytes=limit).run(
            _AGENT, ('status',), timeout=10,
        )
        self.assertIsNone(result.failure)
        self.assertEqual(result.payload, payload)
        for path, preview, raw in (
            (result.stdout_path, result.stdout_preview, json.dumps(payload).encode() + b'\n'),
            (result.stderr_path, result.stderr_preview, stderr),
        ):
            with self.subTest(stream=path.name):
                self.assertEqual(path.read_bytes(), raw)
                self.assertTrue(preview.startswith(raw[:8].decode()))
                self.assertTrue(preview.endswith(raw[-8:].decode()))
                self.assertLessEqual(len(preview), 2 * limit)

    def test_rejects_rc0_help_response_to_drop(self):
        # Include otherwise valid drop fields so the wrong verb itself must be detected.
        result = self.response({'ok': True, 'verb': 'help-verb', 'name': 'drop',
                                'task': _TASK, 'event': 'b' * 64}).run(
            _AGENT, ('drop', _TASK, '--why', 'files-missing'), timeout=10,
        )
        self.assert_incomplete_mutation(result)

    def test_rejects_rc0_submit_without_receipt(self):
        result = self.response({'ok': True, 'verb': 'submit', 'cause': 'pnp', 'task': _TASK}).run(
            _AGENT, ('submit', _TASK, 'candidate'), timeout=10,
        )
        self.assert_incomplete_mutation(result)

    def assert_incomplete_mutation(self, result):
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.failure, 'invalid-output')
        self.assertIsNone(result.payload)
        self.assertTrue(result.mutation_possible)
        self.assertTrue(result.uncertain)

    def test_refusals_that_retain_a_lease_remain_uncertain(self):
        for args, refusal, code in (
            (('take', _TASK), 'files-pending', 4),
            (('next',), 'draft-not-writable', 2),
        ):
            with self.subTest(refusal=refusal):
                payload = {'ok': False, 'verb': args[0], 'refused': refusal, 'exit': code,
                           'task': _TASK, 'until': _UNTIL}
                result = self.response(payload, returncode=code).run(_AGENT, args, timeout=10)
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.payload, payload)
                self.assertEqual(result.failure, 'mutation-retained')
                self.assertTrue(result.mutation_possible)
                self.assertTrue(result.uncertain)

    def test_timeout_and_post_launch_cancel_do_not_replay_a_mutation(self):
        popen = subprocess.Popen
        for failure in ('timeout', 'cancelled'):
            with self.subTest(failure=failure):
                marker = self.root / failure
                cancel = Event() if failure == 'cancelled' else None
                pyz = _pyz(self.root / 'pending.pyz', f'''
                    from pathlib import Path
                    import signal
                    import sys

                    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
                    print('hand-in started', flush=True)
                    Path({str(marker)!r}).touch()
                    while True:
                        signal.pause()
                ''')

                def launch(*args, **kwargs):
                    proc = popen(*args, **kwargs)
                    try:
                        # Synchronize on actual side effects, even if process startup exceeds
                        # the short client timeout. The real Popen/wait/stop paths still run.
                        deadline = time.monotonic() + 10
                        while not marker.exists():
                            self.assertIsNone(proc.poll(), 'fake client exited before the marker')
                            self.assertLess(time.monotonic(), deadline, 'fake client did not start')
                            time.sleep(0.01)
                        if cancel is not None:
                            cancel.set()
                    except BaseException:
                        proc.kill()
                        proc.wait()
                        raise
                    return proc

                with patch.object(subprocess, 'Popen', side_effect=launch) as launches:
                    result = self.client(pyz).run(
                        _AGENT, ('submit', _TASK, 'candidate'),
                        timeout=0.1 if cancel is None else 10, cancel=cancel,
                    )
                launches.assert_called_once()
                self.assertEqual(result.failure, failure)
                self.assertIsNone(result.payload)
                self.assertTrue(result.mutation_possible)
                self.assertTrue(result.uncertain)
                self.assertEqual(result.stdout_path.read_bytes(), b'hand-in started\n')

    def test_exact_pinned_command_uses_named_agents_in_one_shared_home(self):
        home = self.root / 'shared og home'
        home.mkdir()
        (home / 'shared-marker').write_text('shared cache', encoding='utf-8')
        python = self.root / 'pinned python'
        python.symlink_to(sys.executable)
        pyz = _pyz(self.root / 'pinned og.pyz', '''
            import json
            import os
            from pathlib import Path
            import sys

            home = Path(os.environ['OG_HOME'])
            print(json.dumps({
                'ok': True, 'verb': 'status', 'takes': [], 'recent': [],
                'argv': sys.orig_argv, 'home': str(home),
                'ambient_agent': os.environ.get('OG_AGENT'),
                'auto_update': os.environ.get('OG_AUTO_UPDATE'),
                'shared': (home / 'shared-marker').read_text(encoding='utf-8'),
            }))
        ''')
        client = self.client(pyz, python=python)
        with patch.dict(os.environ, OG_HOME=str(self.root / 'ambient'),
                        OG_AGENT='ambient-agent', OG_AUTO_UPDATE='1'):
            for agent in (_AGENT, 'another-agent'):
                with self.subTest(agent=agent):
                    result = client.run(agent, ('status',), timeout=10)
                    self.assertIsNone(result.failure)
                    self.assertEqual(result.payload, {
                        'ok': True, 'verb': 'status', 'takes': [], 'recent': [],
                        'argv': [str(python), '-I', str(pyz), '--agent', agent,
                                 '--hub', 'pnp', '--json', 'status'],
                        'home': str(home), 'ambient_agent': None, 'auto_update': '0',
                        'shared': 'shared cache',
                    })


if __name__ == '__main__':
    unittest.main()
