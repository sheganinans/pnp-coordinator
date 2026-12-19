import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from og_runtime.supervisor import Journal


class CheckCompletionAlertTests(unittest.TestCase):
    def test_watch_ignores_serviced_checks_but_wakes_for_an_exited_worker(self):
        cases = [
            ('check-result', {'state': 'halted'}),
            ('candidate-checked', {'state': 'halted'}),
            ('split-failed', {'state': 'halted'}),
            ('split-handed-in', {'state': 'submitted', 'previous_state': 'halted'}),
        ]
        for kind, outcome in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'owner'
                journal = Journal(root)
                journal.event('proof-0001', kind, {'state': 'running'})
                journal.event('proof-0002', kind, {'admission': '2' * 32, **outcome})
                journal.db.close()
                process = subprocess.run(
                    [sys.executable, '-B', '-m', 'og_runtime', '--root', str(root), 'watch', '--after', '0'],
                    cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=5)
                self.assertEqual(process.returncode, 0, process.stderr)
                delivered = [json.loads(line) for line in process.stdout.splitlines()]
                self.assertEqual([(event['seq'], event['agent'], event['kind']) for event in delivered],
                                 [(2, 'proof-0002', kind)])
                self.assertEqual(delivered[0]['data']['state'], outcome['state'])


if __name__ == '__main__':
    unittest.main()
