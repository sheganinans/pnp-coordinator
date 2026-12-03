#!/usr/bin/env python3
"""One-shot durable 5/15/30-minute Ops wakeups; no desk or worker authority."""
import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

PERIODS = (5, 15, 30)
DESK_UNIT = 'pnp-ec2-desk.service'
INTAKE_POLL = 15
INTAKE_STALL = 90
CHECKS = {
    5: 'Sanity: workers/leases/STOP/intake/resources/receivers; fetch waits, diagnostic contention, stranded repairs, slow publication/readback and replay-alert backlog; follow rollouts.',
    15: 'Flow: preparation/checker/publication/reconciliation/release ages; read-only retry delays, cross-candidate starvation, fetch coalescing, diagnostic bypass and repair custody; fix recurring blockers.',
    30: 'Improvement: compare stage/throughput metrics and rollout outcomes; review all timeliness fronts, lost-alert risk and next evidence-backed fixes; preserve proof and uncertainty gates.',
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


def desk_process():
    result = subprocess.run(
        ['systemctl', '--user', 'show', '--property=LoadState,ActiveState,SubState,MainPID',
         '--', DESK_UNIT], capture_output=True, text=True, timeout=3)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines())
    if fields['LoadState'] == 'not-found':
        return {**fields, 'started': None}
    result.check_returncode()
    pid = int(fields['MainPID'])
    started = None
    if fields['LoadState'] == 'loaded' and fields['ActiveState'] == 'active' and pid > 0:
        try:
            # /proc stat's comm can contain spaces and parentheses. After its
            # closing paren, indexes 0 and 19 are state and starttime.
            process = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
            if process[0] not in ('Z', 'X', 'x'):
                started = process[19]
        except (FileNotFoundError, ProcessLookupError):
            pass
    return {**fields, 'started': started}


def rollout_owner(path, desk, now):
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > 4096):
                return None
            claim = json.loads(file.read(4097))
        if (claim['desk'] == str(desk) and isinstance(claim['rollout'], str)
                and 0 < len(claim['rollout']) <= 128
                and type(claim['drained_at']) in (float, int)
                and type(claim['deadline']) in (float, int)
                and 0 < claim['drained_at'] <= now
                and math.isfinite(claim['deadline']) and claim['deadline'] > claim['drained_at']):
            return claim
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def intake_event(status, service, now, rollout):
    pending = sum(r['action'] == 'next' for r in status['pending'])
    held = len(status['active'])
    capacity = status['capacity']['effective']
    last = status.get('last_intake')
    sent = last['sent_at'] if last else None
    age = max(0, now - sent) if sent is not None else None
    intake = status['intake']
    event = {'service': service, 'available_slots': None if capacity is None else max(0, capacity-held-pending),
             'held': held, 'unknown_takes': pending, 'blocker': intake['blocker'],
             'reconsider_at': intake['reconsider_at'], 'last_next_at': sent, 'last_next_age_s': age,
             'last_next_outcome': last['outcome'] if last else None}
    if status['authority'] != 'authorized' or status['upstream_stop']:
        return None
    if status['intake_draining']:
        if rollout is None:
            return {**event, 'kind': 'deliberate-intake-pause'}
        if now >= rollout['deadline']:
            return {**event, 'kind': 'rollout-drain-overdue', 'rollout': rollout['rollout'],
                    'drained_at': rollout['drained_at'], 'deadline': rollout['deadline']}
        return None
    if not status['intake_armed']:
        return None
    if service['started'] is None:
        return {**event, 'kind': 'desk-service-missing'}
    if event['available_slots'] and intake['blocker'] == 'pending_request':
        return {**event, 'kind': 'intake-recovery-blocked'}
    if (not event['available_slots'] or intake['blocker'] is not None
            or any(at is not None and now < at for at in (intake['reconsider_at'], status['not_before']))
            or (age is not None and age < INTAKE_STALL)):
        return None
    return {**event, 'kind': 'eligible-intake-stalled'}


def sample_intake(desk, rollout, now):
    service = desk_process()
    output = subprocess.check_output([sys.executable, '-B', str(desk), 'status'],
                                     cwd=desk.parent, text=True, timeout=5, stderr=subprocess.PIPE)
    status = json.loads(output)
    return intake_event(status, service, now,
                        rollout_owner(rollout, desk, now) if status['intake_draining'] else None)


def observe_intake(state, event, now):
    """Track a continuous episode; unknown samples must not clear ACK dedup."""
    if event is None:
        state.pop('intake_sample', None)
        return None, state.pop('intake_ack', None) is not None
    kind = event['kind']
    episode = [kind, event.get('rollout'), event.get('drained_at')]
    if kind in ('eligible-intake-stalled', 'intake-recovery-blocked'):
        episode += [event['service']['MainPID'], event['service']['started'], event['last_next_at']]
    ack = state.get('intake_ack')
    changed = ack is not None and ack != episode
    if changed:
        del state['intake_ack']
    if ack == episode:
        return None, False
    sample = state.get('intake_sample')
    if (sample is None or sample['episode'] != episode
            or not 0 <= now - sample['at'] <= INTAKE_POLL * 3):
        sample = {'episode': episode, 'since': now}
    sample['at'] = now
    state['intake_sample'] = sample
    if kind in ('eligible-intake-stalled', 'desk-service-missing', 'intake-recovery-blocked') and now - sample['since'] < INTAKE_STALL:
        return None, changed
    return {**event, 'episode': episode, 'observed_since': sample['since']}, changed


def due(state, now, intake=None):
    if not math.isfinite(now):
        raise ValueError('invalid clock')
    if state['pending'] is not None:
        return state['pending']
    tiers = [p for p in PERIODS if state['next'][str(p)] <= now]
    if not tiers and intake is None:
        return None
    slots = [(p, state['next'][str(p)]) for p in tiers]
    identity = json.dumps([state['epoch'], slots] if intake is None else [state['epoch'], slots, now, intake])
    page = {'id': hashlib.sha256(identity.encode()).hexdigest()[:32], 'observed_at': now,
            'tiers_minutes': tiers, 'checks': [CHECKS[p] for p in tiers],
            'meaning': 'Ops review only; no authority to replay, release, rearm or change budgets'}
    if intake is not None:
        page['intake'] = intake
    return page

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
    if 'intake' in pending:
        state['intake_ack'] = pending['intake']['episode']
    state['last_ack'] = {'id': identity, 'at': at, 'tiers_minutes': pending['tiers_minutes']}
    state['pending'] = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--desk', type=Path, help='exact deployed desk.py (enable EC2 intake observations)')
    parser.add_argument('--rollout-drain', type=Path, help='private current rollout drain declaration')
    parser.add_argument('action', choices=('init', 'wait', 'pending', 'ack'))
    parser.add_argument('id', nargs='?')
    args = parser.parse_args()
    if args.rollout_drain is not None and args.desk is None:
        parser.error('--rollout-drain requires --desk')
    desk = args.desk.resolve() if args.desk is not None else None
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
        sample_at = 0
        while True:
            now = time.time()
            intake = None
            if desk is not None and state['pending'] is None and time.monotonic() >= sample_at:
                try:
                    observed = sample_intake(desk, args.rollout_drain, now)
                    intake, changed = observe_intake(state, observed, now)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    # A failed read is not proof of a missing worker or an
                    # ended episode. Keep the ACK, but reset the dwell clock.
                    state.pop('intake_sample', None)
                else:
                    if changed:
                        save(path, state)
                sample_at = time.monotonic() + INTAKE_POLL
            event = due(state, now, intake)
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
