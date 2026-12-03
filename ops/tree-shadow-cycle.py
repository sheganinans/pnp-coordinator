#!/usr/bin/env python3
"""Collect exact tree snapshots and review changed evidence; never page Ops."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

OPS = Path(__file__).resolve().parent
KEEP = 32
REPORT = re.compile(r'[a-f0-9]{64}\.json')


def run(args):
    os.umask(0o077)
    args.state.mkdir(mode=0o700, exist_ok=True, parents=True)
    info = args.state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('shadow state must be an owner-only directory')
    with (args.state / 'cycle.lock').open('ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('tree-shadow: another review is running', flush=True)
            return
        command = [sys.executable, '-IB', str(OPS / 'tree-shadow-capsules.py'),
                   '--work', str(args.work), '--sessions', str(args.sessions)]
        if args.job:
            command.extend(('--job', args.job))
        capsule = subprocess.check_output(command, timeout=30)
        data = json.loads(capsule)
        if data.get('schema') != 1 or not isinstance(data.get('trees'), list):
            raise ValueError('unknown capsule schema')
        coverage = data['coverage']
        if coverage['ledger'] != 'ok' or coverage['sessions'] not in ('ok', 'not_needed', 'limited'):
            raise ValueError(f"shadow input unavailable: ledger={coverage['ledger']}, sessions={coverage['sessions']}")
        trees = data['trees']
        if not coverage['trees_with_events']:
            print(f"tree-shadow: no bound tree evidence to review ({coverage['selected']} ledger selections)", flush=True)
            return
        # Moving counters are not new evidence on every tick. Cross only the
        # timing boundaries that could change the meaning of prior messages.
        def elapsed(value, cuts):
            return None if value is None else sum(value >= cut for cut in cuts)

        identity = [dict(row, expires_in=elapsed(row['expires_in'], (0, 120)),
                         submitted_age=elapsed(row['submitted_age'], (60,)),
                         checked_age=elapsed(row['checked_age'], (120,))) for row in trees]
        serialized = json.dumps([args.model, identity], separators=(',', ':'), sort_keys=True).encode()
        token = hashlib.sha256(serialized).hexdigest()
        report = args.state / (token + '.json')
        if report.is_file():
            print(f'tree-shadow: unchanged evidence ({len(trees)} trees)', flush=True)
            return
        with tempfile.TemporaryDirectory(prefix='.review.', dir=args.state) as scratch:
            src = Path(scratch) / 'capsule.json'
            src.write_text(json.dumps(data))
            call = [sys.executable, '-IB', str(OPS / 'tree-shadow-review.py'), '--input', str(src),
                    '--report', str(report), '--omp', str(args.omp), '--model', args.model]
            if args.profile:
                call.extend(('--profile', args.profile))
            subprocess.run(call, check=True, timeout=100)
        if not report.is_file() or report.stat().st_size == 0:
            raise ValueError('reviewer did not publish a report')
        reports = [p for p in args.state.iterdir() if REPORT.fullmatch(p.name)
                   and p.is_file() and not p.is_symlink()]
        reports.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in reports[KEEP:]:
            old.unlink()
        print(f'tree-shadow: validated shadow report for {len(trees)} trees: {report.name}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('work', 'sessions', 'state', 'omp'):
        parser.add_argument('--' + option, required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--profile')
    parser.add_argument('--job')
    run(parser.parse_args())


if __name__ == '__main__':
    main()
