"""Prepare one held, undispatched grant locally; never start or acknowledge its lead."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

import desk
import lifecycle
from brief import add_frontier_note_argument, receipt_fields
from frontier_grants import publish as prepare_frontier_grant

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
BASE = WORK / 'proofs'


def current_receipt(gap):
    # Wait for an in-flight scheduler operation instead of treating its local
    # writer lock as a failed preparation. Never hold the lock across Git or gh.
    with desk.writer(WORK, blocking=True) as db:
        now = time.time()
        state = desk.status(WORK, now)
        if (state['authority'] != 'authorized' or gap not in state['undispatched']
                or not any(lease['gap'] == gap and lease['expiry'] > now for lease in state['active'])
                or any(row['gap'] == gap for row in state.get('queued_releases', ()))
                or any(req['gap'] == gap for req in state['pending'])):
            raise ValueError('expected a live, undispatched lease with no queued or pending action')
        receipt = Path(desk.export_receipt(db, WORK, gap))
        posted, token = receipt_fields(receipt)
        return receipt, posted, token


def prepare(gap, ref, evidence, frontier_notes=()):
    receipt, posted, token = current_receipt(gap)
    runs = WORK / 'runs'
    runs.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=f'{gap}-{int(time.time())}-', dir=runs))
    level = posted.get('level')
    if level not in ('warmup', 'solid', 'hard', 'open'):
        level = 'not posted'
    note = run / 'work.md'
    note.write_text(f'# {gap}\n\nPosted level: {level}. Preparation started; no lead dispatched.\n')
    try:
        if ref is None:
            ref = subprocess.check_output(['bash', ROOT / 'proof.sh', 'fetch'], text=True).strip()
        report = run / 'race-dispatch.json'
        with report.open('wb') as out:
            subprocess.run([sys.executable, ROOT / 'race.py', '--ref', ref, '--receipt', receipt],
                           stdout=out, check=True)
        present = json.loads(report.read_bytes())['present']
        if not present:
            tree = run / 'tree'
            subprocess.run(['git', '-C', BASE, 'worktree', 'add', '--quiet', '--detach', tree, ref], check=True)
            subprocess.run(['bash', ROOT / 'proof.sh', 'attach'], stdout=sys.stderr,
                           env={**os.environ, 'PNP_TREE': str(tree)}, check=True)
            (run / 'scratch').mkdir()
            command = [sys.executable, ROOT / 'brief.py', '--checkout', BASE, '--ref', ref, '--receipt', receipt]
            if evidence is not None:
                command.extend(['--evidence', evidence])
            for note_id in frontier_notes:
                command.extend(['--frontier-note', str(note_id)])
            with (run / 'brief.md').open('wb') as out:
                subprocess.run(command, stdout=out, check=True)
        _, _, current_token = current_receipt(gap)
        if current_token != token:
            raise ValueError('lease identity changed during preparation; reconcile before dispatch')
        note.write_text(f'# {gap}\n\nPosted level: {level}. Accepted pin: `{ref}`. '
                        '[Race preflight](race-dispatch.json).\n\n' + (
                            'Exact assigned path is already present; reconcile, do not dispatch.\n' if present else
                            '[Exact brief](brief.md), `tree/`, `scratch/`. Prepared; lead not yet dispatched.\n'))
        result = {'gap': gap, 'run': str(run), 'ref': ref, 'state': 'settled' if present else 'ready'}
        if not present:
            try:
                prepare_frontier_grant(WORK / 'frontier', posted, ref, token)
            except (OSError, ValueError):
                print('prepare: optional frontier grant context unavailable', file=sys.stderr)
            lifecycle.issue(WORK, gap, current_token, run, ref)
            result['completion'] = True
    except (OSError, ValueError, desk.DeskError, sqlite3.Error, subprocess.SubprocessError):
        print(f'prepare: incomplete run retained at {run}', file=sys.stderr)
        raise
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gap', help='one exact gap from desk.py status:undispatched')
    parser.add_argument('--ref', help='exact accepted SHA from proof.sh fetch; omit to fetch it now')
    parser.add_argument('--evidence', type=Path, help='one operator-reviewed reoffer note for brief.py')
    add_frontier_note_argument(parser)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if not desk.valid_gap(args.gap):
            raise ValueError('invalid gap ID')
        result = prepare(args.gap, args.ref, args.evidence, args.frontier_note)
    except subprocess.CalledProcessError as exc:
        parser.exit(1, f'prepare: prerequisite command failed (exit {exc.returncode})\n')
    except sqlite3.Error:
        parser.exit(1, 'prepare: invalid private journal or state I/O failure\n')
    except (desk.DeskError, OSError, ValueError, KeyError) as exc:
        parser.exit(1, f'prepare: {exc}\n')
    print(json.dumps(result))
    return 3 if result['state'] == 'settled' else 0


if __name__ == '__main__':
    raise SystemExit(main())
