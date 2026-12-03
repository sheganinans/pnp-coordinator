#!/usr/bin/env python3
"""Read-only, one-shot phase-sluggishness alerts; never drives proof operations."""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

LIMITS = {'working': 900, 'repair': 120, 'queued': 60, 'checking': 600, 'ready': 120,
          'pushed': 120, 'pr_wait': 120, 'push_pending': 120, 'pr_pending': 120}
REPEAT = 300
NATIVE_TAIL_BYTES = 2 * 1024 * 1024
SESSION_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)
NATIVE_ID = re.compile(r'[A-Za-z0-9_.-]{1,160}')


def _native_endings(path):
    # No content, tool output or credentials leave the transcript. Read only
    # a bounded window and never treat missing evidence as a worker outcome.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('expected an owner-held regular Main transcript')
        first = file.readline(16 * 1024)
        header = json.loads(first) if first.endswith(b'\n') else None
        if isinstance(header, dict) and header.get('type') == 'title':
            # Omp writes a single optional title slot immediately before the header.
            if (type(header.get('v')) is not int or header['v'] != 1
                    or not all(isinstance(header.get(key), str) for key in ('title', 'updatedAt', 'pad'))
                    or header.get('source', 'auto') not in ('auto', 'user')):
                raise ValueError('invalid Main transcript title slot')
            second = file.readline(16 * 1024)
            header = json.loads(second) if second.endswith(b'\n') else None
        session = header.get('id') if isinstance(header, dict) and header.get('type') == 'session' else None
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            raise ValueError('expected an exact Main session header')
        header_end = file.tell()
        if header_end > info.st_size:
            raise OSError('Main transcript changed during the bounded read')
        start = max(header_end, info.st_size - NATIVE_TAIL_BYTES)
        file.seek(start)
        tail = file.read(info.st_size - start)
        if len(tail) != info.st_size - start:
            raise OSError('Main transcript changed during the bounded read')
    if start > header_end:
        tail = tail.partition(b'\n')[2]
    endings = {}
    for line in tail.split(b'\n')[:-1]:
        try:
            entry = json.loads(line)
            if (entry.get('type'), entry.get('customType'), entry.get('attribution')) != (
                    'custom_message', 'async-result', 'agent'):
                continue
            details = entry['details']
            if details['meta']['source'] != {'type': 'report', 'value': 'background job delivery'}:
                continue
            stamp = entry['timestamp']
            if len(stamp) != 24 or not stamp.endswith('Z'):
                continue
            at = datetime.fromisoformat(stamp).timestamp()
            for item in details['jobs']:
                outcome = item.get('status')
                if item.get('type') != 'task' or outcome not in ('completed', 'failed', 'cancelled'):
                    continue
                key = item['jobId'], item['agentId']
                if all(isinstance(part, str) and NATIVE_ID.fullmatch(part) for part in key):
                    if key not in endings or at > endings[key][0]:
                        endings[key] = at, outcome
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            continue
    return session, endings


def snapshot(work, now, native_session=None):
    native_fault = None
    native_scope, endings = None, {}
    if native_session is not None:
        try:
            native_scope, endings = _native_endings(native_session)
        except (OSError, ValueError, RecursionError) as exc:
            native_fault = {'run': 'native-transcript-observer', 'revision': 0, 'phase': 'worker-observer-fault',
                            'error_class': type(exc).__name__, 'meaning': 'native job delivery visibility unavailable'}
    db = sqlite3.connect((work / 'desk/state.sqlite3').absolute().as_uri() + '?mode=ro', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        rows = db.execute('''SELECT l.gap,l.expiry,j.run,j.revision,j.phase,j.submitted_at,
            t.check_started_at,t.check_finished_at,d.at AS dispatched_at FROM lead_job j
            JOIN lease l ON l.id=j.lease
            LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision
            LEFT JOIN dispatched d ON d.lease=j.lease
            WHERE l.closed IS NULL''').fetchall()
        custody = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='runner_check_custody'").fetchone():
            custody = db.execute('''SELECT l.gap,l.expiry,l.id AS lease,j.run,j.revision,j.phase,j.source_sha
                FROM runner_check_custody c JOIN lead_job j
                  ON j.lease=c.lease AND j.run=c.run AND j.revision=c.revision AND j.source_sha=c.source_sha
                JOIN lease l ON l.id=j.lease
                WHERE c.incident=1 AND l.closed IS NULL AND j.phase IN ('checking','check_cancelling')
                AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
                ORDER BY l.gap''').fetchall()
        workers = []
        if endings and db.execute("SELECT 1 FROM sqlite_master WHERE name='native_dispatch'").fetchone():
            workers = db.execute('''SELECT l.gap,l.expiry,l.id AS lease,j.run,j.revision,j.phase,
                                          n.job,n.agent,n.attempt,d.at
                FROM native_dispatch n JOIN lead_job j ON j.lease=n.lease AND j.run=n.run AND j.base=n.ref
                JOIN lease l ON l.id=j.lease JOIN dispatched d ON d.lease=l.id
                WHERE n.phase='dispatched' AND n.session=? AND l.closed IS NULL
                AND j.phase IN ('working','repair')
                AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
                AND NOT EXISTS(SELECT 1 FROM release_queue q WHERE q.lease=l.id)
                AND NOT EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id
                               AND r.action='release' AND r.outcome IS NULL)
                ORDER BY l.gap''', (native_scope,)).fetchall()
    finally:
        db.close()
    alerts = [{'gap': row['gap'], 'run': Path(row['run']).name, 'revision': row['revision'],
               'phase': 'checker-custody', 'job_phase': row['phase'], 'source_sha256': row['source_sha'],
               'generation': hashlib.sha256(row['lease'].encode('ascii')).hexdigest(),
               'lease_expired': row['expiry'] <= now, 'source': 'runner_check_custody + lead_job + lease, read-only',
               'meaning': 'exact checker custody unproved; no authority to replay, signal or release'}
              for row in custody]
    if native_fault is not None:
        alerts.append(native_fault)
    for row in workers:
        ending = endings.get((row['job'], row['agent']))
        if ending is None or ending[0] < row['at']:
            continue
        alerts.append({'gap': row['gap'], 'run': Path(row['run']).name, 'revision': row['revision'],
                       'phase': 'worker-custody', 'job_phase': row['phase'], 'native_status': ending[1],
                       'attempt': row['attempt'], 'session': native_scope, 'job': row['job'], 'agent': row['agent'],
                       'generation': hashlib.sha256(row['lease'].encode('ascii')).hexdigest(),
                       'lease_expired': row['expiry'] <= now, 'source': 'Main async-result + exact native receipt',
                       'meaning': 'original native task settled without a current completion decision; review only'})
    for row in rows:
        phase = row['phase']
        if phase not in LIMITS:
            continue
        start = (row['dispatched_at'] if phase == 'working' else row['submitted_at']
                 if phase in ('queued', 'repair') else row['check_started_at']
                 if phase == 'checking' else row['check_finished_at'])
        if start is None or now - start < LIMITS[phase]:
            continue
        alerts.append({'gap': row['gap'], 'run': Path(row['run']).name,
                       'revision': row['revision'], 'phase': phase,
                       'age_s': round(now-start), 'threshold_s': LIMITS[phase],
                       'age_basis': ('dispatch' if phase == 'working' else 'submission'
                                     if phase in ('queued', 'repair') else 'checker start'
                                     if phase == 'checking' else 'checker pass'),
                       'lease_expired': row['expiry'] <= now,
                       'source': 'lead_job + lead_timing + lease, read-only',
                       'meaning': 'slow phase; not proof failure or authority to replay/release'})
    return alerts


def key(event):
    phase = event['phase']
    if phase == 'worker-custody':
        return ':'.join((event['generation'], event['attempt'], str(event['revision']), phase))
    if phase == 'checker-custody':
        return ':'.join((event['generation'], event['run'], str(event['revision']), phase))
    group = 'publication' if phase in ('ready', 'pushed', 'pr_wait', 'push_pending', 'pr_pending') else phase
    return ':'.join((event['run'], str(event['revision']), group))


def save(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--work', required=True, type=Path)
    p.add_argument('--state', required=True, type=Path)
    p.add_argument('--native-session', type=Path, help='optional exact owner-held Main JSONL for positive native job endings')
    p.add_argument('command', choices=('wait', 'pending', 'ack', 'snapshot'))
    p.add_argument('id', nargs='?')
    args = p.parse_args()
    if args.native_session is not None and (not args.native_session.is_absolute() or args.native_session.suffix != '.jsonl'):
        p.error('--native-session must be an absolute path to the exact Main JSONL')
    os.umask(0o077)
    if args.command == 'snapshot':
        print(json.dumps(snapshot(args.work, time.time(), args.native_session)), flush=True)
        return
    args.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(args.state)+'.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(args.state.read_text()) if args.state.exists() else {'reported': {}, 'pending': None}
        if args.command == 'ack':
            pending = state['pending']
            if pending is None or pending['id'] != args.id:
                p.error('ACK must match the exact pending phase page')
            for event in pending['events']:
                state['reported'][key(event)] = pending['at']
            state['pending'] = None
            save(args.state, state)
            print(json.dumps({'ack': args.id}), flush=True)
            return
        if args.command == 'pending':
            print(json.dumps(state['pending']), flush=True)
            return
        while True:
            if state['pending'] is not None:
                print(json.dumps(state['pending']), flush=True)
                return
            now = time.time()
            try:
                observed = snapshot(args.work, now, args.native_session)
                active = {key(event) for event in observed}
                state['reported'] = {k: t for k, t in state['reported'].items() if k in active}
                events = [event for event in observed if now-state['reported'].get(key(event), 0) >= REPEAT]
            except (sqlite3.Error, OSError) as exc:
                events = [{'run': 'phase-observer', 'revision': 0, 'phase': 'observer-fault',
                           'error_class': type(exc).__name__, 'meaning': 'phase visibility unavailable; inspect exact observer'}]
            if events:
                digest = hashlib.sha256(json.dumps([now, events], sort_keys=True).encode()).hexdigest()[:32]
                state['pending'] = {'id': digest, 'at': now, 'events': events}
                save(args.state, state)
                print(json.dumps(state['pending']), flush=True)
                return
            time.sleep(5)


if __name__ == '__main__':
    main()
