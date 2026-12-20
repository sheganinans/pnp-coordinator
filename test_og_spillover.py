import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import threading

from og_runtime.generations import GenerationStore
from test_og_runtime import RuntimeTestCase, _pyz
import hashlib


class SpilloverTests(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        self.store = GenerationStore(self.root / 'generations')
        self.old, self.new, self.other = [self.release(label) for label in ('old', 'new', 'other')]
        self.store.activate(self.old.id)

    def release(self, label):
        archive = _pyz(self.root / (label + '.pyz'), 'label = ' + repr(label))
        return self.store.register(
            python=sys.executable, ogzip=archive,
            sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), version='2.3.32',
            worker_argv=('worker', label), model_settings={'model': 'fixture'})

    def test_rollout_and_rollback_preserve_held_and_acquiring_generations(self):
        self.store.bind('held', 'worker-1')
        acquiring = self.store.active()
        if acquiring is None:
            self.fail('active generation disappeared before acquisition')
        self.store.activate(self.new.id, expected_current=self.old.id)
        self.store.bind('acquiring', 'worker-2', generation_id=acquiring.id)
        self.assertEqual(self.store.bind('fresh', 'worker-3'), self.new)
        self.store.rollback(self.old.id, expected_current=self.new.id)
        reopened = GenerationStore(self.store.root)
        self.assertEqual(reopened.bind('after-rollback', 'worker-4'), self.old)
        self.assertEqual(reopened.binding('held', 'worker-1'), self.old)
        self.assertEqual(reopened.binding('acquiring', 'worker-2'), self.old)
        self.assertEqual(reopened.binding('fresh', 'worker-3'), self.new)

    def test_stale_rollback_cannot_replace_a_newer_promotion(self):
        self.store.activate(self.new.id, expected_current=self.old.id)
        self.store.activate(self.other.id, expected_current=self.new.id)
        with self.assertRaisesRegex(ValueError, 'active generation changed'):
            self.store.rollback(self.old.id, expected_current=self.new.id)
        self.assertEqual(self.store.active(), self.other)

    def test_only_one_concurrent_promotion_can_win(self):
        barrier = threading.Barrier(2)

        def promote(generation):
            barrier.wait()
            try:
                return self.store.activate(generation.id, expected_current=self.old.id).id
            except ValueError as exc:
                self.assertIn('active generation changed', str(exc))
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(promote, (self.new, self.other)))
        winners = [value for value in results if value is not None]
        self.assertEqual(len(winners), 1)
        active = self.store.active()
        self.assertEqual(active.id if active else None, winners[0])

    def test_invalid_target_does_not_change_the_selection(self):
        self.new.ogzip.chmod(0o600)
        self.new.ogzip.write_bytes(b'corrupt')
        with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
            self.store.activate(self.new.id, expected_current=self.old.id)
        self.assertEqual(self.store.active(), self.old)

    def test_cli_stale_guard_and_successful_rollback(self):
        def command(verb, target, expected):
            return subprocess.run(
                [sys.executable, '-B', '-m', 'og_runtime', '--root', str(self.root),
                 verb, target.id, '--expect-current', expected.id],
                cwd=Path(__file__).resolve().parent, capture_output=True, text=True)

        result = command('activate', self.new, self.old)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['future_admissions_generation'], self.new.id)
        result = command('activate', self.other, self.old)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('active generation changed', result.stderr)
        self.assertEqual(self.store.active(), self.new)
        result = command('rollback', self.old, self.new)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store.active(), self.old)
