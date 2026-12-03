#!/usr/bin/env python3
"""Collect and review proof-tree evidence; route findings to Proof Ops."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

OPS = Path(__file__).resolve().parent
KEEP = 32
REPORT = re.compile(r'[a-f0-9]{64}\.json')
MAIL = ('/home/ace/.local/state/pnp/runtime/python/bin/python3', '-IB',
        '/usr/local/lib/pnp-coordination/coord_mail.py', 'tree-shadow', 'send')
MAILBOX = Path('/var/lib/pnp-coordination/mailbox/tree-shadow')


def send_findings(report, origin, ssh_config):
    commands = []
    for tree in json.loads(report.read_bytes())['trees']:
        for finding in tree['findings']:
            disposition, category = finding['disposition'], finding['category']
            evidence = ','.join(sorted(finding['evidence']))
            scope = f"{origin}:{tree['gap']}:{tree['job']}:r{tree['revision']}"
            key = hashlib.sha256(f'{scope}:{disposition}:{category}:{evidence}'.encode()).hexdigest()
            mail_id = 'tree-shadow-' + key[:48]
            observations = '; '.join(f'{ref}: {label}' for ref, label in sorted(finding.get('observations', {}).items()))
            summary = f'Shadow {disposition}/{category}; {scope}; events {evidence}.'
            if observations:
                summary += ' ' + observations + '.'
            commands.append((MAILBOX / (mail_id + '.json'),
                             [*MAIL, mail_id, 'finding', summary,
                              '--ref', f'tree transcript {scope} / {evidence}',
                              '--action', 'Review the evidence; not proof or lease authority.']))
    if not commands:
        return
    if ssh_config is not None:
        ssh = shutil.which('ssh')
        if ssh is None:
            raise ValueError('shadow mail requires ssh')
        subprocess.run([ssh, '-T', '-F', ssh_config, '-o', 'BatchMode=yes', 'pnp-ec2',
                        ' && '.join(f'(test -f {shlex.quote(str(path))} || {shlex.join(cmd)})'
                                    for path, cmd in commands)],
                       stdout=subprocess.DEVNULL, timeout=25, check=True)
    else:
        for path, command in commands:
            if not path.is_file():
                subprocess.run(command, stdout=subprocess.DEVNULL, timeout=3, check=True)


def saved_reports(state):
    return sorted((p for p in state.iterdir() if REPORT.fullmatch(p.name)
                   and p.is_file() and not p.is_symlink()), key=lambda p: p.stat().st_mtime_ns)


def deliver(args):
    if not args.mail_origin:
        return
    for report in saved_reports(args.state):
        sent = report.with_suffix('.sent')
        if not sent.exists():
            send_findings(report, args.mail_origin, args.mail_ssh_config)
            sent.touch(mode=0o600, exist_ok=False)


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
        if json.loads(capsule)['coverage']['ledger'] == 'unavailable':
            time.sleep(0.5)
            capsule = subprocess.check_output(command, timeout=30)
        data = json.loads(capsule)
        if data.get('schema') != 1 or not isinstance(data.get('trees'), list):
            raise ValueError('unknown capsule schema')
        coverage = data['coverage']
        if coverage['ledger'] != 'ok' or coverage['sessions'] not in ('ok', 'not_needed', 'limited'):
            raise ValueError(f"shadow input unavailable: ledger={coverage['ledger']}, sessions={coverage['sessions']}")
        trees = data['trees']
        if not coverage['trees_with_events']:
            deliver(args)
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
            deliver(args)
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
        deliver(args)
        for old in saved_reports(args.state)[:-KEEP]:
            old.unlink()
            old.with_suffix('.sent').unlink(missing_ok=True)
        print(f'tree-shadow: validated shadow report for {len(trees)} trees: {report.name}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('work', 'sessions', 'state', 'omp'):
        parser.add_argument('--' + option, required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--profile')
    parser.add_argument('--job')
    parser.add_argument('--mail-origin', choices=('main', 'laptop'), default=os.getenv('PNP_SHADOW_MAIL_ORIGIN'))
    parser.add_argument('--mail-ssh-config', default=os.getenv('PNP_SHADOW_MAIL_SSH_CONFIG') or None)
    args = parser.parse_args()
    if ((args.mail_origin == 'laptop') != (args.mail_ssh_config is not None)
            or (args.mail_origin and args.job)):
        parser.error('laptop mail requires pinned SSH config; historical exact-job runs cannot mail')
    run(args)


if __name__ == '__main__':
    main()
