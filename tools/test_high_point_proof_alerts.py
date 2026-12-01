from contextlib import closing, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, mock


spec = spec_from_file_location('high_point_proof_alerts', Path(__file__).with_name('high-point-proof-alerts.py'))
assert spec is not None and spec.loader is not None
alerts = module_from_spec(spec)
spec.loader.exec_module(alerts)


class HighPointProofAlerts(TestCase):
    def test_credit_arrival_on_either_side_of_main_and_deduplication_after_restart(self):
        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()

        def land(*numbers):
            for n in numbers:
                (outside / f'L_meta_{n}.lean').write_text('example : True := trivial\n')
            git('add', '.')
            git('commit', '-qm', 'Land proofs')
            sha = git('rev-parse', 'HEAD')
            git('update-ref', alerts.REF, sha)
            return sha

        def credit(n, points, kind='proof'):
            return dict(kind=kind, lemma_id=f'L-meta-{n}', points=points, at='2026-12-01T10:00:10Z')

        def scan(*rows):
            frame = dict(at='2026-12-01T10:00:30Z', credits_since_export=list(rows))
            output = StringIO()
            with mock.patch.object(alerts, '_live', return_value=frame), closing(alerts._open(state)) as db, redirect_stdout(output):
                alerts._scan(db, root / '.git', now, 120, 500)
            return output.getvalue()

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / 'mirror'
            root.mkdir()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.test')
            git('config', 'commit.gpgsign', 'false')
            outside = root / alerts.PATH
            outside.mkdir(parents=True)
            state = Path(tmp) / 'state.db'
            start = alerts._epoch('2026-12-01T10:00:00Z')
            now = start
            land(100)
            self.assertEqual(scan(), '')

            # An old proof, a non-proof credit and a feed-only record never alert.
            now += 60
            self.assertEqual(scan(credit(100, 900), credit(101, 125), credit(102, 900, 'cut'), credit(999, 900)), '')
            single = land(101, 102)
            self.assertEqual(scan(), f'high-point proof alert L-meta-101: 125 public points; {alerts.COMMITS}{single}\n')

            # No individual proof qualifies. Only credits for this exact landing can sum to a batch.
            batch = land(*range(201, 206))
            other = land(206)
            self.assertEqual(scan(*(credit(n, 100) for n in range(201, 205)), credit(206, 100)), '')
            self.assertNotEqual(batch, other)
            self.assertEqual(scan(credit(205, 100)),
                             f'high-point proof alert batch: 500 public points across 5 listed proofs; '
                             f'largest L-meta-201 (100); {alerts.COMMITS}{batch}\n')
            self.assertEqual(scan(credit(101, 125), credit(205, 100)), '')
