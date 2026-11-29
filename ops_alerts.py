"""Read-only public status transitions and local desk journal alert filtering."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from upstream_policy import _site_bytes


WORK = Path('.workdir')
STATUS_URL = 'https://pequalnp.com/status.json'
STATUS_PERIOD = 60
ORDINARY_NOTICE_PERIOD = 120
COMPONENTS = ('desk', 'checker')
GAP = r'L-[a-z0-9]+(?:-[a-z0-9]+)+'
RISK = re.compile(rf'^(renewal at risk|lease expired) ({GAP});')
REQUEST = re.compile(r'^request ([0-9a-f]{24}) uncertain\b')
JOURNAL = (r'^(scheduler ready |invalid private file or state I/O failure;|pnp-ec2-desk\.service: Main process exited,|'
           r'named next |request [0-9a-f]+ uncertain|gone |withdrawn |upstream STOP |renewal at risk |lease expired )')
JOB = re.compile(r'[A-Za-z0-9_-]{1,100}')


def utc_epoch(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('expected timestamp with timezone')
    return parsed.timestamp()


def status_delta(data, prior, now):
    if data['schema'] != 'pequalnp.status/1':
        raise ValueError('unknown status schema')
    at = utc_epoch(data['updated_at'])
    if not now-240 <= at <= now+30 or at < prior.get('at', 0):
        raise ValueError('stale or future status snapshot')
    components = dict(prior.get('components', {}))
    alerts = []
    for name in COMPONENTS:
        status = data['components'][name]
        checked = utc_epoch(status['checked_at'])
        if not now-240 <= checked <= now+30:
            raise ValueError('stale or future component snapshot')
        if status['state'] not in ('outage', 'operational'):
            continue  # Unknown, maintenance and degraded do not clear an outage.
        down = status['state'] == 'outage'
        if down != components.get(name, False):
            alert = 'outage' if down else 'recovered'
            alerts.append(f'upstream status {name} {alert}; observed {data["updated_at"]} https://pequalnp.com/status')
        components[name] = down
    return {'at': at, 'components': components}, alerts


def status_watch(work):
    state = work/'ops-alerts/status.json'
    state.parent.mkdir(parents=True, exist_ok=True)
    prior = json.loads(state.read_bytes()) if state.exists() else {}
    ready = False
    fault = False
    while True:
        try:
            data = json.loads(_site_bytes(STATUS_URL))
            next_state, notices = status_delta(data, prior, time.time())
            for notice in notices:
                print(notice, flush=True)
            if next_state != prior:
                temp = state.with_suffix('.tmp')
                temp.write_text(json.dumps(next_state)+'\n')
                temp.replace(state)
                prior = next_state
            if not ready or fault:
                print('upstream status ready; advisory desk and checker status', flush=True)
            ready, fault = True, False
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
            if not fault:
                print(f'upstream status source unavailable: {type(exc).__name__}', flush=True)
            fault = True
        time.sleep(STATUS_PERIOD)


def ledger(work):
    uri = (work/'desk/state.sqlite3').resolve().as_uri()+'?mode=ro'
    return closing(sqlite3.connect(uri, uri=True, timeout=0.20))


def lease_alert(db, kind, gap, at):
    rows = db.execute('''SELECT j.run,j.revision,j.ready IS NOT NULL,j.pr,j.phase,n.job,l.expiry
        FROM lease l JOIN lead_job j ON j.lease=l.id
        JOIN dispatched d ON d.lease=l.id LEFT JOIN lease_grant g ON g.lease=l.id
        LEFT JOIN native_dispatch n ON n.lease=l.id AND n.run=j.run AND n.phase='dispatched'
        WHERE l.gap=? AND l.closed IS NULL AND d.at<=? AND coalesce(g.received,d.at)<=?''',
                      (gap, at, at)).fetchall()
    if len(rows) != 1:
        return None
    path, revision, checked, pr, phase, job, expires = rows[0]
    expired = kind == 'lease expired'
    if expired != (expires <= at):
        return None
    run = Path(path).name
    if re.fullmatch(re.escape(gap)+r'-[0-9]+-[a-z0-9_]{4,16}', run) is None:
        return None
    if checked and pr is None and phase not in ('submitted', 'settled', 'release') and (
            not expired or at-expires <= 120):
        bound = f'; bound native job {job}' if isinstance(job, str) and JOB.fullmatch(job) else ''
        return '-', f'{kind} {gap}; {run} revision {revision} is checked locally with no confirmed PR{bound}'
    if isinstance(job, str) and JOB.fullmatch(job):
        return job, f'{kind} {gap}; {run} has a running Worker ({job})'
    return None


class DeskFilter:
    def __init__(self, work):
        self.work = work
        self.first_notice = None
        self.last_ordinary = None
        self.suppressed = 0

    def request(self, identity, at):
        try:
            with ledger(self.work) as db:
                row = db.execute('''SELECT r.action,r.gap,r.status,i.mode FROM request r
                    LEFT JOIN request_intake i ON i.request=r.id WHERE r.id=?''', (identity,)).fetchone()
                ordinary = row == ('next', None, 503, 'ordinary')
        except (OSError, sqlite3.Error):
            row, ordinary = None, False
        if not ordinary:
            action, gap, status, _ = row or ('unclassified', None, None, None)
            target = f' {gap}' if isinstance(gap, str) and re.fullmatch(GAP, gap) else ''
            action = action if action in ('beat', 'release', 'next') else 'unclassified'
            http = f'HTTP {status}' if type(status) is int else 'no confirmed HTTP status'
            return '-', f'{action}{target} {identity} uncertain ({http}); reconcile exact request'
        last_ordinary = self.last_ordinary
        self.last_ordinary = at
        if self.first_notice is None or (last_ordinary is not None and at-last_ordinary >= ORDINARY_NOTICE_PERIOD):
            self.first_notice, self.suppressed = at, 0
            return '-', f'ordinary intake returned HTTP 503; exact outcomes retained (first {identity})'
        self.suppressed += 1
        if at-self.first_notice >= ORDINARY_NOTICE_PERIOD:
            repeats = self.suppressed
            self.first_notice, self.suppressed = at, 0
            return '-', f'ordinary intake: {repeats} more HTTP 503 responses; exact outcomes retained (latest {identity})'
        return None

    def event(self, record):
        message = record.get('MESSAGE')
        if not isinstance(message, str) or re.match(JOURNAL, message) is None:
            return None
        try:
            at = int(record['__REALTIME_TIMESTAMP'])/1_000_000
        except (KeyError, TypeError, ValueError):
            return None
        if match := REQUEST.match(message):
            return self.request(match[1], at)
        if match := RISK.match(message):
            try:
                with ledger(self.work) as db:
                    return lease_alert(db, match[1], match[2], at)
            except (OSError, sqlite3.Error):
                return '-', f'could not resolve exact lease-risk alert for {match[2]}; inspect local state'
        return '-', message.replace('\n', ' ').replace('\t', ' ')


def desk_stream(work):
    monitor = DeskFilter(work)
    for line in sys.stdin:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and (event := monitor.event(record)):
            print(f'{event[0]}\t{event[1]}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('status-watch','desk-stream','journal-pattern'))
    parser.add_argument('--work', type=Path, default=WORK)
    args = parser.parse_args()
    if args.mode == 'journal-pattern':
        print(JOURNAL)
    elif args.mode == 'status-watch':
        os.umask(0o077)
        status_watch(args.work)
    else:
        desk_stream(args.work)


if __name__ == '__main__':
    main()
