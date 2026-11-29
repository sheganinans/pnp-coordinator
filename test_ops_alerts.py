from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from ops_alerts import DeskFilter, lease_alert, status_delta


class OperationalAlerts(TestCase):
    def test_source_fault_does_not_clear_an_outage(self):
        now = 1_795_967_900
        def feed(at, desk, checker):
            stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
            return dict(schema='pequalnp.status/1', updated_at=stamp, components={
                'desk': dict(state=desk, checked_at=stamp), 'checker': dict(state=checker, checked_at=stamp)})
        state, alerts = status_delta(feed(now,'outage','operational'),{},now)
        self.assertEqual([a.split(';')[0] for a in alerts], ['upstream status desk outage'])
        with self.assertRaises(ValueError):
            status_delta(feed(now-500,'operational','operational'),state,now+60)
        state, alerts = status_delta(feed(now+60,'unknown','outage'),state,now+60)
        self.assertEqual([a.split(';')[0] for a in alerts], ['upstream status checker outage'])
        _, alerts = status_delta(feed(now+120,'operational','outage'),state,now+120)
        self.assertEqual([a.split(';')[0] for a in alerts], ['upstream status desk recovered'])

    def test_coalesces_only_ordinary_503_and_never_release_or_final_beat(self):
        with TemporaryDirectory() as temporary:
            work = Path(temporary)
            (work/'desk').mkdir()
            db = sqlite3.connect(work/'desk/state.sqlite3')
            try:
                db.executescript('CREATE TABLE request(id,action,gap,status); CREATE TABLE request_intake(request,mode);')
                actions = [('next',None,503,'ordinary'), ('next',None,503,'ordinary'), ('release','L-meta-8',503,None),
                           ('beat','L-meta-8',503,None), ('next',None,503,'hard'), ('next',None,None,'ordinary'),
                           ('next',None,503,'ordinary'), ('next',None,503,'ordinary')]
                for i,(action,gap,status,mode) in enumerate(actions):
                    key = f'{i+1:024x}'
                    db.execute('INSERT INTO request VALUES(?,?,?,?)',(key,action,gap,status))
                    if mode:
                        db.execute('INSERT INTO request_intake VALUES(?,?)',(key,mode))
                db.commit()
                monitor = DeskFilter(work)
                def notice(index, when):
                    return monitor.request(f'{index:024x}',when)
                def message(index, when):
                    result = notice(index, when)
                    assert result is not None
                    return result[1]
                self.assertIn('first', message(1,1000))
                self.assertIsNone(notice(2,1040))
                for index, expect in enumerate(('release L-meta-8','beat L-meta-8','next ','no confirmed HTTP status'), 3):
                    self.assertIn(expect,message(index,1080))
                self.assertIn('2 more',message(7,1121))
                self.assertIn('first',message(8,1250))
            finally:
                db.close()

    def test_lease_warning_routes_the_exact_bound_worker_or_checked_unpublished_run(self):
        with sqlite3.connect(':memory:') as db:
            db.executescript('''CREATE TABLE lease(id,gap,closed,expiry);
                CREATE TABLE lead_job(lease,run,revision,ready,pr,phase);
                CREATE TABLE dispatched(lease,at); CREATE TABLE lease_grant(lease,received);
                CREATE TABLE native_dispatch(lease,run,phase,job,agent);''')
            gap='L-meta-8'
            run='/private/L-meta-8-1700000000-abc123'
            db.execute('INSERT INTO lease VALUES(?,?,NULL,?)',('new',gap,1050))
            db.execute('INSERT INTO lead_job VALUES(?,?,0,NULL,NULL,?)',('new',run,'working'))
            db.execute('INSERT INTO dispatched VALUES(?,?)',('new',1000))
            db.execute('INSERT INTO lease_grant VALUES(?,?)',('new',990))
            db.execute('INSERT INTO native_dispatch VALUES(?,?,?,?,?)',('new',run,'dispatched','ProofExact','agent'))
            self.assertIsNone(lease_alert(db,'lease expired',gap,900))
            risk = lease_alert(db,'renewal at risk',gap,1020)
            assert risk is not None
            self.assertEqual(risk[0],'ProofExact')
            old = lease_alert(db,'lease expired',gap,1200)
            assert old is not None
            self.assertEqual(old[0],'ProofExact')
            db.execute("UPDATE lead_job SET phase='pr_wait', revision=2, ready='blob'")
            db.execute('UPDATE native_dispatch SET job=NULL')
            self.assertIsNone(lease_alert(db,'lease expired',gap,1200))
            expiry = lease_alert(db,'lease expired',gap,1051)
            assert expiry is not None
            job,text = expiry
            self.assertEqual(job,'-')
            self.assertIn('revision 2 is checked locally with no confirmed PR',text)
            db.execute('UPDATE lead_job SET pr=123')
            self.assertIsNone(lease_alert(db,'lease expired',gap,1051))
