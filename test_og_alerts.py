import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from og_runtime.supervisor import Journal


class CheckCompletionAlertTests(unittest.TestCase):
    def test_watch_ignores_serviced_checks_but_wakes_for_an_exited_worker(self):
        for kind in ('check-result', 'candidate-checked'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'owner'
                journal = Journal(root)
                journal.event('proof-0001', kind, {'state': 'running'})
                journal.event('proof-0002', kind, {'state': 'halted', 'admission': '2' * 32})
                journal.db.close()
                process = subprocess.run(
                    [sys.executable, '-B', '-m', 'og_runtime', '--root', str(root), 'watch', '--after', '0'],
                    cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=5)
                self.assertEqual(process.returncode, 0, process.stderr)
                delivered = [json.loads(line) for line in process.stdout.splitlines()]
                self.assertEqual([(event['seq'], event['agent'], event['kind']) for event in delivered],
                                 [(2, 'proof-0002', kind)])
                self.assertEqual(delivered[0]['data']['state'], 'halted')


if __name__ == '__main__':
    unittest.main()
