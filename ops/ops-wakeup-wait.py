#!/usr/bin/env python3
"""One-shot durable 5/15/30-minute Ops wakeups; no desk or worker authority."""
import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time

PERIODS = (5, 15, 30)
CHECKS = {
    5: 'Sanity: actual workers, leases/STOP, intake, queues, resources, receivers; follow pending rollouts.',
    15: 'Flow: preparation/checker/publication/release ages, growing queues and recurring failures.',
    30: 'Improvement: comparable throughput, rollout outcomes, recurrence and next priorities.',
}


def save(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            json.dump(state, file, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def load(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as file:
        info = os.fstat(file.fileno())
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('wakeup state must be owner-private')
        state = json.load(file)
    if (state.get('version') != 1 or not math.isfinite(state['epoch'])
            or set(state['next']) != {str(p) for p in PERIODS}
            or not all(type(v) in (int, float) and math.isfinite(v) for v in state['next'].values())):
        raise ValueError('invalid wakeup state; preserve it for reconciliation')
    return state


def due(state, now):
    if not math.isfinite(now):
        raise ValueError('invalid clock')
    if state['pending'] is not None:
        return state['pending']
    tiers = [p for p in PERIODS if state['next'][str(p)] <= now]
    if not tiers:
        return None
    identity = json.dumps([state['epoch'], [(p, state['next'][str(p)]) for p in tiers]])
    return {'id': hashlib.sha256(identity.encode()).hexdigest()[:32], 'observed_at': now,
            'tiers_minutes': tiers, 'checks': [CHECKS[p] for p in tiers],
            'meaning': 'Ops review only; no authority to replay, release, rearm or change budgets'}


def acknowledge(state, identity, now):
    pending = state['pending']
    if pending is None or pending['id'] != identity:
        raise ValueError('ACK does not match the pending wake')
    # Skip missed ticks, not the work: the one pending page names every due tier.
    # A backward clock cannot put a handled slot back on the due queue.
    at = max(now, pending['observed_at'])
    for tier in pending['tiers_minutes']:
        period = tier * 60
        state['next'][str(tier)] = state['epoch'] + (math.floor((at - state['epoch']) / period) + 1) * period
    state['last_ack'] = {'id': identity, 'at': at, 'tiers_minutes': pending['tiers_minutes']}
    state['pending'] = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('action', choices=('init', 'wait', 'pending', 'ack'))
    parser.add_argument('id', nargs='?')
    args = parser.parse_args()
    path = args.state.absolute()
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        parser.error('state parent must be owner-controlled')
    os.umask(0o077)
    fd = os.open(str(path) + '.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'init':
            if os.path.lexists(path):
                raise ValueError('state exists; adopt it rather than resetting the cadence')
            now = time.time()
            state = {'version': 1, 'epoch': now, 'next': {str(p): now for p in PERIODS},
                     'pending': None, 'last_ack': None}
            save(path, state)
            return
        state = load(path)
        if args.action == 'ack':
            acknowledge(state, args.id, time.time())
            save(path, state)
            print(json.dumps({'ack': args.id}), flush=True)
            return
        if args.action == 'pending':
            print(json.dumps(state['pending']), flush=True)
            return
        while True:
            now = time.time()
            event = due(state, now)
            if event is not None:
                state['pending'] = event
                save(path, state)  # Durable before the finite job completes and forces a turn.
                print(json.dumps(event), flush=True)
                return
            time.sleep(min(5, max(0.1, min(state['next'].values()) - now)))
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f'Ops wakeup receiver stopped: {exc}') from None
