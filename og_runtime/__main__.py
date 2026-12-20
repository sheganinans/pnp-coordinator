"""Pinned og coordinator commands; no legacy services or compatibility paths."""
import argparse
from collections import Counter
import json
from pathlib import Path
import signal
import sqlite3
import statistics
import sys
import hashlib
import shutil
import time

from .feedback import FeedbackFollower, feedback_events, feedback_snapshot
from .generations import GenerationStore
from .supervisor import Supervisor, atomic, _TERMINAL_STAGES


def database(root):
    return sqlite3.connect('file:' + str(root / 'runtime.sqlite') + '?mode=ro', uri=True)


def snapshot(root):
    with database(root) as db:
        rows = {agent: json.loads(data) for agent, data in db.execute('SELECT agent,data FROM slots')}
        latest = db.execute('SELECT max(seq),max(at) FROM events').fetchone()
    return {'states': dict(Counter(r['state'] for r in rows.values())), 'slots': rows,
            'latest_sequence': latest[0], 'latest_event_at': latest[1]}


def metrics(root):
    receipts = {}
    submitted, durations, dispositions = set(), [], {}
    with database(root) as db:
        for at, kind, raw in db.execute('SELECT at,kind,data FROM events ORDER BY seq'):
            data = json.loads(raw)
            if kind in ('handed-in', 'split-handed-in'):
                task = data.get('admission') or data.get('task')
                if task and task not in submitted:
                    submitted.add(task)
                    if data.get('admitted'):
                        durations.append(data['submitted'] - data['admitted'])
            if data.get('admitted') and data.get('state') == 'closed':
                dispositions[data.get('admission') or data.get('task')] = data.get('closed', at) - data['admitted']
            payload = data.get('payload')
            if not isinstance(payload, dict):
                continue
            for row in payload.get('takes', []) + payload.get('recent', []):
                for hand in row.get('hand_ins', []):
                    receipt = hand.get('receipt') or {}
                    if receipt.get('id'):
                        previous = receipts.get(receipt['id'], {})
                        accepted_at = previous.get('first_observed_accepted_at')
                        if accepted_at is None and hand.get('stage') in ('proved', 'passed', 'accepted', 'refuted'):
                            accepted_at = at
                        receipts[receipt['id']] = {'task': row.get('task'), 'stage': hand.get('stage'),
                                                  'kind': receipt.get('kind'), 'observed': at,
                                                  'first_observed_accepted_at': accepted_at}
    for receipt_id, observed in feedback_snapshot(root).get('receipts', {}).items():
        previous = receipts.get(receipt_id)
        if previous is None:
            receipts[receipt_id] = observed
            continue
        accepted_times = [value for value in (
            previous.get('first_observed_accepted_at'), observed.get('first_observed_accepted_at'))
            if value is not None]
        old_terminal = previous.get('stage') in _TERMINAL_STAGES
        new_terminal = observed.get('stage') in _TERMINAL_STAGES
        newer = (observed.get('observed') or 0) >= (previous.get('observed') or 0)
        selected = observed if (new_terminal and not old_terminal or
                                new_terminal == old_terminal and newer) else previous
        receipts[receipt_id] = {**selected,
                               'first_observed_accepted_at': min(accepted_times) if accepted_times else None}
    accepted = [r for r in receipts.values() if r['stage'] in ('proved', 'passed', 'accepted', 'refuted') and r['kind'] != 'split']
    return {'submitted_tasks': len(submitted), 'accepted_answers_observed': len(accepted),
            'accepted_first_observed_last_hour': sum(r['first_observed_accepted_at'] is not None and r['first_observed_accepted_at'] >= time.time() - 3600 for r in accepted),
            'take_to_disposition_mean_seconds': statistics.mean(dispositions.values()) if dispositions else None,
            'take_to_disposition_median_seconds': statistics.median(dispositions.values()) if dispositions else None,
            'take_to_submit_mean_seconds': statistics.mean(durations) if durations else None,
            'take_to_submit_median_seconds': statistics.median(durations) if durations else None,
            'receipts': receipts, 'note': 'Hub verdicts, not local checks or GitHub PR counts. Missing observations remain unknown.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='new private runtime state directory')
    commands = parser.add_subparsers(dest='verb', required=True)
    reg = commands.add_parser('register')
    reg.add_argument('manifest', type=Path)
    for name in ('activate', 'rollback'):
        select = commands.add_parser(name)
        select.add_argument('generation')
        select.add_argument('--expect-current', help='reject a stale concurrent promotion or rollback')
    run = commands.add_parser('run')
    run.add_argument('--og-home', required=True)
    run.add_argument('--config', required=True)
    commands.add_parser('status')
    commands.add_parser('metrics')
    events = commands.add_parser('events')
    events.add_argument('--after', type=int, default=0)
    events.add_argument('--count', type=int, default=100)
    watch = commands.add_parser('watch')
    watch.add_argument('--after', type=int, required=True)
    feedback_run = commands.add_parser('feedback-run')
    feedback_run.add_argument('--og-home', required=True)
    feedback_run.add_argument('--once', action='store_true')
    for name in ('feedback-events', 'feedback-watch'):
        feedback_command = commands.add_parser(name)
        feedback_command.add_argument('--after', type=int, default=0, required=name == 'feedback-watch')
        feedback_command.add_argument('--count', type=int, default=100)
    init = commands.add_parser('init')
    for name in ('og-zip', 'og-sha256', 'og-version', 'model-profile', 'bwrap', 'omp', 'python',
                 'model', 'thinking', 'service-tier'):
        init.add_argument('--' + name, required=True)
    init.add_argument('--slots', type=int, default=80)
    init.add_argument('--checker-slots', type=int, default=8)
    for name in ('resume', 'release', 'reconcile'):
        cmd = commands.add_parser(name)
        cmd.add_argument('agent')
        cmd.add_argument('--task', required=True, help='full exact task hash; never inferred from slot occupancy')
        if name == 'release':
            cmd.add_argument('--reason', required=True)
            cmd.add_argument('--text', default='')
    args = parser.parse_args()
    root = args.root.resolve()
    if args.verb == 'init':
        if not 1 <= args.slots <= 256 or not 1 <= args.checker_slots <= 64:
            raise ValueError('invalid slot counts')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        source = Path(__file__).resolve().parent
        digest = hashlib.sha256(b''.join((source / name).read_bytes() for name in ('isolate.py', 'proofctl'))).hexdigest()
        bundle = root / 'workers' / digest
        bundle.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ('isolate.py', 'proofctl'):
            dest = bundle / name
            if not dest.exists():
                shutil.copyfile(source / name, dest)
                dest.chmod(0o500 if name == 'proofctl' else 0o400)
            if dest.read_bytes() != (source / name).read_bytes():
                raise ValueError('worker bundle changed')
        model = {'model': args.model, 'thinking': args.thinking, 'service_tier': args.service_tier}
        worker = [str(Path(args.python).resolve()), str(bundle / 'isolate.py'),
                  '--bwrap', str(Path(args.bwrap).resolve()), '--workspace', '{workspace}',
                  '--ipc', '{ipc}',
                  '--profile', str(Path(args.model_profile).resolve()),
                  '--omp', str(Path(args.omp).resolve()), '--python', str(Path(args.python).resolve()),
                  '--model', '{model}', '--thinking', '{thinking}', '--service-tier', '{service_tier}']
        generation = GenerationStore(root / 'generations').register(
            python=args.python, ogzip=args.og_zip, sha256=args.og_sha256, version=args.og_version,
            worker_argv=worker, model_settings=model)
        config = root / 'config.json'
        if not config.exists():
            atomic(config, {'slots': args.slots, 'checker_slots': args.checker_slots, 'armed': False,
                            'status_seconds': 30, 'stall_seconds': 900})
        print(json.dumps({'registered_generation': generation.id, 'config': str(config),
                          'armed': False, 'note': 'Not activated. Set up official authentication and sandbox before arming.'}))
    elif args.verb == 'register':
        manifest = json.loads(args.manifest.read_text())
        generation = GenerationStore(root / 'generations').register(**manifest)
        print(generation.id)
    elif args.verb in ('activate', 'rollback'):
        getattr(GenerationStore(root / 'generations'), args.verb)(
            args.generation, expected_current=args.expect_current)
        print(json.dumps({'future_admissions_generation': args.generation,
                          'held_admissions': 'unchanged', 'owner_restart': False}))
    elif args.verb == 'run':
        owner = Supervisor(root, args.og_home, args.config)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: owner.stop.set())
        owner.run()
    elif args.verb == 'status':
        print(json.dumps(snapshot(root), indent=2))
    elif args.verb == 'metrics':
        print(json.dumps(metrics(root), indent=2))
    elif args.verb == 'feedback-run':
        follower = FeedbackFollower(root, args.og_home, poll_seconds=1)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: follower.stop.set())
        try:
            if args.once:
                print(json.dumps(follower.poll()))
            else:
                follower.run()
        except KeyboardInterrupt:
            pass
        finally:
            follower.close()
    elif args.verb in ('feedback-events', 'feedback-watch'):
        cursor = args.after
        while True:
            rows = feedback_events(root, after=cursor, count=min(max(args.count, 1), 1000))
            for row in rows:
                print(json.dumps(row), flush=True)
                cursor = row['seq']
            if rows or args.verb == 'feedback-events':
                break
            time.sleep(1)
    elif args.verb in ('events', 'watch'):
        cursor = args.after
        while True:
            with database(root) as db:
                rows = db.execute('SELECT seq,at,agent,kind,data FROM events WHERE seq>? ORDER BY seq LIMIT ?', (cursor, min(max(getattr(args, 'count', 100), 1), 1000))).fetchall()
            emitted = False
            for seq, at, agent, kind, data in rows:
                cursor = seq
                completion = kind in {'check-result', 'candidate-checked', 'split-failed', 'split-handed-in'}
                details = json.loads(data) if completion else None
                completed_without_worker = (details is not None and
                                            (details.get('state') == 'halted' or
                                             kind == 'split-handed-in' and details.get('previous_state') == 'halted'))
                if args.verb == 'events' or completed_without_worker or kind in {'stalled-worker-alert', 'worker-halted', 'worker-exited', 'admission-uncertain', 'admission-error', 'admission-review', 'recovered-uncertainty', 'check-cleanup-unknown', 'owner-error', 'launch-failed', 'verdict', 'service-error', 'control-refused'}:
                    print(json.dumps({'seq': seq, 'at': at, 'agent': agent, 'kind': kind,
                                      'data': details if details is not None else json.loads(data)}), flush=True)
                    emitted = True
            if args.verb == 'events' or emitted:
                break
            time.sleep(1)
    else:
        # Queue to the existing owner; never instantiate another live desk writer.
        control = {'verb': args.verb, 'agent': args.agent, 'task': args.task,
                   'reason': getattr(args, 'reason', None), 'text': getattr(args, 'text', '')}
        import uuid
        path = root / 'controls' / (uuid.uuid4().hex + '.json')
        atomic(path, control)
        print(json.dumps({'queued': str(path), 'confirmation': 'inspect events; queued is not completed'}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
