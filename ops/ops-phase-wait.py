#!/usr/bin/env python3
"""Read-only, one-shot phase-sluggishness alerts; never drives proof operations."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time

LIMITS = {'working': 900, 'repair': 120, 'queued': 60, 'checking': 600, 'ready': 120,
          'pushed': 120, 'pr_wait': 120, 'push_pending': 120, 'pr_pending': 120}
REPEAT = 300


def snapshot(work, now):
    db = sqlite3.connect((work / 'desk/state.sqlite3').absolute().as_uri() + '?mode=ro', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute('''SELECT l.gap,l.expiry,j.run,j.revision,j.phase,j.submitted_at,
            t.check_started_at,t.check_finished_at,d.at AS dispatched_at FROM lead_job j
            JOIN lease l ON l.id=j.lease
            LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision
            LEFT JOIN dispatched d ON d.lease=j.lease
            WHERE l.closed IS NULL''').fetchall()
    finally:
        db.close()
    alerts = []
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
    p.add_argument('command', choices=('wait', 'pending', 'ack', 'snapshot'))
    p.add_argument('id', nargs='?')
    args = p.parse_args()
    os.umask(0o077)
    if args.command == 'snapshot':
        print(json.dumps(snapshot(args.work, time.time())), flush=True)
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
                observed = snapshot(args.work, now)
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
