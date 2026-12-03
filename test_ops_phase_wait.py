import importlib.util
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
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

    def test_finite_wait_pages_a_new_exact_custody_incident_without_an_age_threshold(self):
        self.issue('check_cancelling', age=0)
        digest = 'f' * 64
        self.db.executescript('''ALTER TABLE lead_job ADD source_sha TEXT;
          CREATE TABLE retired(id TEXT);
          CREATE TABLE runner_check_custody(lease TEXT,run TEXT,revision INTEGER,source_sha TEXT,incident INTEGER);
          INSERT INTO runner_check_custody VALUES('a','/private/run42',1,'obsolete',1);''')
        self.db.execute('UPDATE lead_job SET source_sha=?', (digest,))
        self.db.commit()
        self.assertEqual(observer.snapshot(self.work, 10000), [])
        self.db.execute('INSERT INTO runner_check_custody VALUES(?,?,?,?,1)', ('a', '/private/run42', 2, digest))
        self.db.commit()
        command = [sys.executable, str(SCRIPT), '--work', str(self.work), '--state', str(self.state)]
        page = json.loads(subprocess.check_output([*command, 'wait'], text=True, timeout=3))
        event, = page['events']
        self.assertEqual((event['run'], event['revision'], event['source_sha256'], event['phase'], event['job_phase']),
                         ('run42', 2, digest, 'checker-custody', 'check_cancelling'))
        self.assertNotIn('age_s', event)
        self.assertEqual(json.loads(subprocess.check_output([*command, 'pending'], text=True, timeout=3)), page)
        subprocess.run([*command, 'ack', page['id']], check=True, capture_output=True, timeout=3)
        self.assertEqual(json.loads(self.state.read_text())['reported'][observer.key(event)], page['at'])

    def test_old_host_transcript_ends_only_the_exact_held_worker_receipt(self):
        now = time.time()
        self.issue('working', age=0, now=now)
        session = '10000000-0000-0000-0000-000000000000'
        attempt = 'a' * 32
        self.db.executescript('''ALTER TABLE lead_job ADD base TEXT;
          CREATE TABLE retired(id TEXT);
          CREATE TABLE release_queue(lease TEXT);
          CREATE TABLE request(lease TEXT,action TEXT,outcome TEXT);
          CREATE TABLE native_dispatch(lease TEXT,run TEXT,ref TEXT,attempt TEXT,session TEXT,
                                       phase TEXT,job TEXT,agent TEXT);
          UPDATE lead_job SET base='pin';''')
        self.db.execute('INSERT INTO native_dispatch VALUES(?,?,?,?,?,?,?,?)',
                        ('a', '/private/run42', 'pin', attempt, session, 'dispatched', 'exact-job', 'exact-agent'))
        self.db.commit()
        transcript = self.work / 'main.jsonl'
        header = {'type': 'session', 'version': 3, 'id': session, 'cwd': '/fixture/home'}
        title = {'type': 'title', 'v': 1, 'title': 'Private fixture title', 'source': 'user',
                 'updatedAt': '2026-12-01T00:00:00.000Z', 'pad': ''}
        title['pad'] = ' ' * (255 - len(json.dumps(title, separators=(',', ':'))))
        self.assertEqual(len(json.dumps(title, separators=(',', ':'))) + 1, 256)

        def delivery(at, *, job='exact-job', agent='exact-agent', status='completed'):
            return {'type': 'custom_message', 'customType': 'async-result', 'attribution': 'agent',
                    'timestamp': datetime.fromtimestamp(at, timezone.utc).isoformat(timespec='milliseconds')[:-6] + 'Z',
                    'content': 'private transcript contents must not leave the reader',
                    'details': {'meta': {'source': {'type': 'report', 'value': 'background job delivery'}},
                                'jobs': [{'type': 'task', 'status': status, 'jobId': job, 'agentId': agent}]}}

        def write_rows(*rows):
            transcript.write_text(''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in rows))

        old = delivery(now - 1)
        wrong_job = delivery(now + 1, job='different-job')
        wrong_agent = delivery(now + 1, agent='different-agent')
        running = delivery(now + 1, status='running')
        ended = delivery(now + 1, status='failed')
        write_rows(header, old, wrong_job, wrong_agent, running)
        with transcript.open('a') as file:
            file.write(json.dumps(ended))  # A partial append is not evidence.
        self.assertEqual(observer.snapshot(self.work, now, transcript), [])
        write_rows(dict(header, id='20000000-0000-0000-0000-000000000000'), ended)
        self.assertEqual(observer.snapshot(self.work, now, transcript), [])
        for prefix in ([dict(title, v=2)], [title, title], [{'type': 'message'}]):
            write_rows(*prefix, header, ended)
            event, = observer.snapshot(self.work, now, transcript)
            self.assertEqual(event['phase'], 'worker-observer-fault')
        write_rows(title, header, ended)
        command = [sys.executable, str(SCRIPT), '--work', str(self.work), '--state', str(self.state),
                   '--native-session', str(transcript)]
        page = json.loads(subprocess.check_output([*command, 'wait'], text=True, timeout=3))
        event, = page['events']
        self.assertEqual((event['phase'], event['job_phase'], event['run'], event['revision'], event['native_status']),
                         ('worker-custody', 'working', 'run42', 2, 'failed'))
        self.assertEqual((event['attempt'], event['session'], event['job'], event['agent']),
                         (attempt, session, 'exact-job', 'exact-agent'))
        self.assertNotIn('private transcript contents', json.dumps(page))
        self.assertEqual(json.loads(subprocess.check_output([*command, 'pending'], text=True, timeout=3)), page)
        self.db.execute("UPDATE lead_job SET phase='release'")
        self.db.commit()
        self.assertEqual(observer.snapshot(self.work, now, transcript), [])


if __name__ == '__main__':
    unittest.main()
