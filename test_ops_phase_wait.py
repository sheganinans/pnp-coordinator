import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).parent / 'ops/ops-phase-wait.py'
spec = importlib.util.spec_from_file_location('ops_phase_wait', SCRIPT)
assert spec is not None and spec.loader is not None
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


class PhaseAlerts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        (self.work/'desk').mkdir()
        self.state = self.work/'phase.json'
        self.db = sqlite3.connect(self.work/'desk/state.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE lease(id TEXT,gap TEXT,expiry REAL,closed TEXT);
          CREATE TABLE lead_job(lease TEXT,run TEXT,revision INTEGER,phase TEXT,submitted_at REAL);
          CREATE TABLE lead_timing(lease TEXT,revision INTEGER,check_started_at REAL,check_finished_at REAL);
          CREATE TABLE dispatched(lease TEXT,at REAL);''')

    def issue(self, phase, *, age, now=10000, closed=None):
        self.db.execute('INSERT INTO lease VALUES(?,?,?,?)', ('a','L-meta-42',now+100,closed))
        self.db.execute('INSERT INTO lead_job VALUES(?,?,?,?,?)', ('a','/private/run42',2,phase,now-age))
        self.db.execute('INSERT INTO lead_timing VALUES(?,?,?,?)', ('a',2,now-age,now-age))
        self.db.execute('INSERT INTO dispatched VALUES(?,?)', ('a',now-age))
        self.db.commit()

    def test_phase_threshold_boundary_and_exact_scope(self):
        for phase, threshold in observer.LIMITS.items():
            with self.subTest(phase=phase):
                for table in ('lease','lead_job','lead_timing','dispatched'):
                    self.db.execute('DELETE FROM '+table)
                self.issue(phase,age=threshold-1)
                self.assertEqual(observer.snapshot(self.work,10000),[])
                alert, = observer.snapshot(self.work,10001)
                self.assertEqual((alert['gap'],alert['revision'],alert['phase']),('L-meta-42',2,phase))
                self.assertEqual(alert['age_s'],threshold)

    def test_closed_scope_is_not_a_slow_worker(self):
        self.issue('ready',age=1000,closed='submitted')
        self.assertEqual(observer.snapshot(self.work,10000),[])

    def test_unknown_timing_is_not_invented(self):
        self.issue('checking',age=1000)
        self.db.execute('UPDATE lead_timing SET check_started_at=NULL')
        self.db.commit()
        self.assertEqual(observer.snapshot(self.work,10000),[])

    def test_publication_progress_does_not_repeat_same_backlog_page(self):
        event = {'run': 'run42', 'revision': 2, 'phase': 'ready'}
        self.assertEqual(observer.key(event), observer.key({**event, 'phase': 'pr_wait'}))
        self.assertNotEqual(observer.key(event), observer.key({**event, 'revision': 3}))

    def test_pending_alert_survives_restart_until_exact_ack(self):
        self.issue('ready',age=1000,now=0)
        command=[sys.executable,str(SCRIPT),'--work',str(self.work),'--state',str(self.state)]
        first=json.loads(subprocess.check_output([*command,'wait'],text=True,timeout=5))
        second=json.loads(subprocess.check_output([*command,'wait'],text=True,timeout=5))
        self.assertEqual(first,second)
        failed=subprocess.run([*command,'ack','wrong'],capture_output=True,timeout=5)
        self.assertNotEqual(failed.returncode,0)
        subprocess.run([*command,'ack',first['id']],check=True,capture_output=True,timeout=5)
        saved=json.loads(self.state.read_text())
        self.assertIsNone(saved['pending'])
        self.assertEqual(saved['reported'][observer.key(first['events'][0])],first['at'])


if __name__ == '__main__':
    unittest.main()
