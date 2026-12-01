#!/usr/bin/env python3
"""Attach read-only Proof Ops alerts to an Omp session; never start a producer."""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import closing

import proof_evidence_alerts
import provider_error_alerts
import slow_proof_alerts

OWNER = 'pnp-gleam-desk-owner.service'
WORKERS = 'pnp-gleam-managed-candidate.service'
STOP = 'pnp-gleam-accepted-stop-feed.service'
FEEDBACK = 'pnp-gleam-feedback.service'
STALL_REVIEW_SECONDS = 300
PATTERNS = {
    OWNER: r'^native (?:desk owner ready|intake repair confirmed PR [1-9][0-9]* head [0-9a-f]{40}$|intake .*(?:held:|STOP))',
    WORKERS: r'^Starting proof daemon:',
    STOP: r'(?!)',  # Native snapshot watches STOP presence and staleness.
    STOP.removesuffix('.service') + '.timer': r'(?!)',
    FEEDBACK: r'^native feedback discovery(?: ready|:| \{.*"unverified": [1-9])',
    'pnp-ec2-repair.service': r'^(?:repair (?:pending |inbox health )|github feedback (?:pending |incomplete ))',
    'pnp-ec2-github-alerts.service': r'^github inbox (?:alert |fault |ready;)',
    'pnp-ec2-github-discussions.service': r'^priority discussion (?:alert |fault |ready;)',
    'pnp-ec2-github-gap-alerts.service': r'^github gap (?:alert |fault |ready;)',
    'pnp-ec2-upstream-status.service': r'^upstream status ',
    'pnp-ec2-policy.service': r'^upstream policy (?:review |source |fault|ready)',
    'pnp-ec2-proof-recovery.service': r'^(?:proof recovery|checked proof) ',
}
UNIT_FAILURE = re.compile(r'^(?:Failed to |.*(?:Main process exited|Failed with result|Scheduled restart job|Deactivated successfully))')
GAP = re.compile(r'L-[A-Za-z0-9-]+')
SHA = re.compile(r'[0-9a-f]{40}')


def emit(topic, message):
    print(f'ops alert {topic} {message}', flush=True)


def journal_signal(entry):
    manager_unit = entry.get('USER_UNIT') or entry.get('UNIT')
    unit = manager_unit or entry.get('_SYSTEMD_USER_UNIT')
    message = entry.get('MESSAGE')
    if unit not in PATTERNS or not isinstance(message, str):
        return None
    if manager_unit == unit and UNIT_FAILURE.match(message):
        if unit == STOP and 'Deactivated successfully' in message:
            return None  # successful completion is normal for this oneshot
        return unit, 'unit changed state; inspect its systemd journal'
    if not re.search(PATTERNS[unit], message):
        return None
    if unit == WORKERS:
        return unit, 'managed proof daemon started'
    if unit == OWNER and message != 'native desk owner ready' and not message.startswith('native intake repair confirmed PR '):
        return unit, 'native owner reported a hold or STOP fault; inspect its exact journal event'
    if unit == FEEDBACK and message != 'native feedback discovery ready':
        return unit, 'native publication discovery incomplete; inspect the observer journal'
    return unit, ' '.join(message.split())[:512]


def watch_journal(since, once):
    command = ['journalctl', '--user', '--since', since, '--no-pager', '-o', 'json']
    for unit in PATTERNS:
        command.extend(('-u', unit))
    if not once:
        command += ['--follow', '--no-tail']
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        emit('journal', 'attached to native and upstream producer units')
        owner_holds = {}
        try:
            for line in proc.stdout:
                entry = json.loads(line)
                event = journal_signal(entry)
                if event is None:
                    continue
                unit, message = event
                if unit == OWNER and 'reported a hold' in message:
                    now = time.monotonic()
                    owner_holds = {key: last for key, last in owner_holds.items() if now - last < 60}
                    key = entry['MESSAGE']
                    if key in owner_holds:
                        continue
                    owner_holds[key] = now
                stamp = entry.get('__REALTIME_TIMESTAMP', '')
                if isinstance(stamp, str) and stamp.isascii() and stamp.isdecimal() and len(stamp) > 6:
                    message = f'@{stamp[:-6]}.{stamp[-6:]} {message}'
                emit(unit, message)
        finally:
            if proc.poll() is None:
                proc.terminate()
        if proc.wait() != 0 or not once:
            raise RuntimeError('journal follower ended')


def stop_health(directory, now):
    try:
        stamp = (directory / 'checked-at').lstat()
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size != 0 or not 0 <= now - stamp.st_mtime <= 120:
            return 'accepted STOP feed is stale or invalid'
        try:
            (directory / 'STOP').lstat()
        except FileNotFoundError:
            return None
        return 'accepted STOP marker present'
    except OSError:
        return 'accepted STOP feed unavailable'


def native_snapshot(path, now_ms):
    issues, confirmed, ended = set(), set(), set()
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('BEGIN')
        (armed, stopped), = db.execute('SELECT armed,stopped FROM intake_control WHERE singleton=1 AND version=1')
        leases = list(db.execute('SELECT gap,terminal,halted,admitted,issued_at,expires_at FROM intake_leases WHERE closed=0'))
        counts = {'armed': bool(armed), 'stopped': bool(stopped), 'held': 0, 'admitted': 0}
        for gap, terminal, halted, admitted, issued, expiry in leases:
            gap = gap if GAP.fullmatch(gap) else 'unknown gap'
            counts['held'] += not terminal
            counts['admitted'] += bool(admitted and not halted and not terminal)
            if not halted and (terminal or expiry <= now_ms):
                issues.add(f'{gap}: ended or expired scope awaiting scoped halt')
            elif not (halted or terminal or admitted) and now_ms - issued >= 20_000:
                issues.add(f'{gap}: live grant still unadmitted')
        for attempt, kind in db.execute('SELECT id,kind FROM intake_attempts WHERE outcome IS NULL AND sent<=?', (now_ms - 20_000,)):
            issues.add(f'desk {kind} attempt {attempt}: awaiting exact readback')
        for gap, take in db.execute('SELECT gap,take_attempt FROM intake_leases WHERE terminal=1'):
            ended.add((take, gap if GAP.fullmatch(gap) else 'unknown gap'))
        for gap, number, head, phase in db.execute('SELECT gap,pr_number,commit_sha,phase FROM intake_publication'):
            if not GAP.fullmatch(gap) or not SHA.fullmatch(head):
                raise ValueError('unexpected native publication identity')
            if phase == 'confirmed' and number > 0:
                confirmed.add((number, head, gap))
            elif phase in ('push', 'fork', 'pull'):
                issues.add(f'{gap}: publication awaiting exact confirmation')
            else:
                raise ValueError('unexpected native publication phase')
    return counts, issues, confirmed, ended


def watch_native(state, stop_dir, once, registry=None, alert_state=None, evidence_state=None,
                 provider_errors=False, tool_diagnostics=False):
    old_counts, old_issues, old_confirmed, healthy = None, set(), None, True
    publication_since = {}
    old_ended = None
    slow_health = None
    provider_incomplete = False
    tool_incomplete = False
    evidence_healthy = None
    stall_incomplete = False
    next_stall_review = 0.0
    while True:
        now = time.time()
        review_trigger = False
        stop_fault = stop_health(stop_dir, now)
        try:
            counts, issues, confirmed, ended = native_snapshot(state / 'intake.sqlite3', int(now * 1000))
            if stop_fault:
                issues.add(stop_fault)
            publications = {issue for issue in issues if issue.endswith('publication awaiting exact confirmation')}
            publication_since = {issue: publication_since.get(issue, now) for issue in publications}
            if not once:
                issues -= {issue for issue, first in publication_since.items() if now - first < 20}
            new_issues = issues - old_issues
            review_trigger = bool(new_issues)
            if counts != old_counts or not healthy:
                emit('native', json.dumps(dict(counts, confirmed_prs=len(confirmed)), sort_keys=True))
            for issue in sorted(new_issues):
                emit('native', issue)
            for issue in sorted(old_issues - issues):
                emit('native', f'no longer listed: {issue}; reconcile the exact outcome')
            if old_confirmed is not None:
                for number, head, gap in sorted(confirmed - old_confirmed):
                    emit('publication', f'{gap} https://github.com/open-goat/pequalnp-proofs/pull/{number} head={head}')
            if old_ended is not None:
                for take, gap in sorted(ended - old_ended):
                    emit('native', f'{gap}: exact grant ended (take attempt {take}); confirm scoped closure')
            old_ended = ended
            old_counts, old_issues, old_confirmed, healthy = counts, issues, confirmed, True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            if healthy:
                emit('native', 'journal unavailable or incompatible; check the bound owner and state path')
            healthy = False
        if registry is not None and healthy and not stop_fault:
            try:
                alerts, incomplete = slow_proof_alerts.scan(
                    state / 'intake.sqlite3', registry, alert_state, int(now * 1000),
                    lambda: stop_health(stop_dir, time.time()) is None,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError):
                alerts, incomplete = [], True
            if slow_health != incomplete:
                emit('slow-proof', 'evidence unavailable for at least one scope' if incomplete else
                     'attached to the read-only slow-phase evidence')
                slow_health = incomplete
            for message in alerts:
                emit('slow-proof', message)
            review_trigger |= bool(alerts)
        if provider_errors and healthy and not stop_fault:
            try:
                codes, incomplete = provider_error_alerts.scan(
                    state / 'intake.sqlite3', registry, alert_state, int(now * 1000),
                    lambda: stop_health(stop_dir, time.time()) is None,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError):
                codes, incomplete = [], True
            if incomplete and not provider_incomplete:
                emit('provider-error-health', 'diagnostic evidence incomplete')
            provider_incomplete = incomplete
            for code in codes:
                emit('provider-error', code)
            review_trigger |= bool(codes)
        if tool_diagnostics and healthy and not stop_fault:
            try:
                codes, incomplete = provider_error_alerts.scan_tools(
                    state / 'intake.sqlite3', registry, alert_state, int(now * 1000),
                    lambda: stop_health(stop_dir, time.time()) is None,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError):
                codes, incomplete = [], True
            if incomplete and not tool_incomplete:
                emit('tool-diagnostic-health', 'diagnostic evidence incomplete')
            tool_incomplete = incomplete
            for code in codes:
                category = 'checker-fault' if code == provider_error_alerts.CHECKER_CODE else 'tool-diagnostic'
                emit(category, code)
            review_trigger |= bool(codes)
        if registry is not None and healthy and not stop_fault:
            clock = time.monotonic()
            due = clock >= next_stall_review
            if once or due or review_trigger:
                if due:
                    next_stall_review = clock + STALL_REVIEW_SECONDS
                try:
                    advisories, incomplete = slow_proof_alerts.scan_stalls(
                        state / 'intake.sqlite3', registry, alert_state, int(now * 1000),
                        lambda: stop_health(stop_dir, time.time()) is None,
                    )
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    advisories, incomplete = [], True
                if incomplete and not stall_incomplete:
                    emit('proof-stall-health', 'stall evidence incomplete')
                stall_incomplete = incomplete
                for message in advisories:
                    emit('proof-stall-review', message)
        if once:
            return 0 if (healthy and not stop_fault and slow_health is not True
                         and not provider_incomplete and not tool_incomplete) else 1
        if evidence_state is not None:
            try:
                proof_evidence_alerts.deliver(evidence_state, emit)
                if evidence_healthy is not True:
                    emit('proof-evidence', 'attached to the reviewed evidence outbox')
                evidence_healthy = True
            except (sqlite3.Error, OSError, ValueError, subprocess.SubprocessError):
                if evidence_healthy is not False:
                    emit('proof-evidence', 'delivery unavailable; reviewed evidence retained')
                evidence_healthy = False
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='source', required=True)
    journal = commands.add_parser('journal')
    journal.add_argument('--since', default='now')
    journal.add_argument('--once', action='store_true')
    native = commands.add_parser('native')
    native.add_argument('state', type=Path, help='bound desk-owner STATE, not a managed registry')
    native.add_argument('stop_dir', type=Path, help='trusted directory containing checked-at and optional STOP')
    native.add_argument('--registry', type=Path, help='bound managed handoff.sqlite3 for scope evidence')
    native.add_argument('--alert-state', type=Path, help='private local scope evidence cursor database')
    native.add_argument('--evidence-state', type=Path, help='private reviewed proof evidence queue (watch only)')
    native.add_argument('--provider-errors', action='store_true', help='read committed Worker diagnostic codes')
    native.add_argument('--tool-diagnostics', action='store_true',
                        help='read committed native tool diagnostics and Verify checker faults')
    native.add_argument('--once', action='store_true')
    pending = commands.add_parser('tool-pending', help='list one page of redacted unhandled tool alerts')
    pending.add_argument('alert_state', type=Path)
    ack = commands.add_parser('tool-ack', help='acknowledge exact handled tool alert IDs')
    ack.add_argument('alert_state', type=Path)
    ack.add_argument('ids', nargs='+')
    args = parser.parse_args()
    if args.source == 'native' and bool(args.registry) != bool(args.alert_state):
        native.error('--registry and --alert-state must be provided together')
    if args.source == 'native' and args.provider_errors and args.registry is None:
        native.error('--provider-errors requires --registry and --alert-state')
    if args.source == 'native' and args.tool_diagnostics and args.registry is None:
        native.error('--tool-diagnostics requires --registry and --alert-state')
    if args.source == 'native' and args.once and args.evidence_state is not None:
        native.error('--evidence-state requires the persistent reader')
    try:
        if args.source == 'journal':
            watch_journal(args.since, args.once)
        elif args.source == 'tool-pending':
            print(json.dumps(provider_error_alerts.pending_tools(args.alert_state)))
        elif args.source == 'tool-ack':
            print(json.dumps({'removed': provider_error_alerts.ack_tools(args.alert_state, args.ids)}))
        else:
            os.umask(0o077)
            return watch_native(args.state.resolve(), args.stop_dir, args.once,
                                args.registry.resolve() if args.registry else None, args.alert_state,
                                args.evidence_state, args.provider_errors, args.tool_diagnostics)
    except BrokenPipeError:
        return 1
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        emit(args.source, 'attachment failed; inspect the source before retrying')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
