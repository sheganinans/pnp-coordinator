"""Prepare one held, undispatched grant locally; never start or acknowledge its lead."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

import desk
import lifecycle
import native_dispatch
import own_publication
import research_signal
from brief import UnsupportedCheckerMode, add_frontier_note_argument, only_core_imports, receipt_fields
from frontier_grants import publish as prepare_frontier_grant

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
PREPARE_TIMEOUT = 120
PREPARATION_ERRORS = (OSError, ValueError, desk.DeskError, sqlite3.Error, subprocess.SubprocessError, KeyError)


class Ineligible(ValueError):
    """The exact generation is no longer eligible for preparation."""


class PreparationFault(Exception):
    def __init__(self, run, phase, cause):
        self.run, self.phase, self.cause = run, phase, cause
        super().__init__(f'preparation failed ({phase}: {cause}); incomplete run retained')


def _fault(run, phase, error):
    if isinstance(error, UnsupportedCheckerMode):
        cause = 'unsupported_checker_mode'
    elif isinstance(error, subprocess.TimeoutExpired):
        cause = 'timeout'
    elif isinstance(error, subprocess.CalledProcessError):
        cause = 'child_exit'
    elif isinstance(error, sqlite3.Error):
        cause = 'journal_error'
    elif isinstance(error, OSError):
        cause = 'local_io'
    elif isinstance(error, desk.DeskError):
        cause = 'lease_guard'
    else:
        cause = 'invalid_input'
    try:
        (run / 'prepare-fault.json').write_text(json.dumps({'phase': phase, 'cause': cause}) + '\n')
    except OSError:
        pass  # The same redacted diagnosis still reaches the watcher/CLI.
    return PreparationFault(run, phase, cause)


def ownership(work):
    """One preparation owner: the supervised watcher or a manual fallback."""
    return desk._desk_lock(work, 'dispatch-sweep.lock', 'another preparation owner is active')


def _guard_stop(work):
    try:
        desk._guard_stop(work)
    except desk._UpstreamStopped as exc:
        raise Ineligible(str(exc)) from None


def _current_receipt(work, gap, expected_lease, clock):
    _guard_stop(work)
    # Consult the short local journal, not the writer lock held across desk IO.
    with desk._journal(desk._desk_directory(work)) as db:
        db.execute('BEGIN')
        return _eligible_receipt(work, db, gap, expected_lease, clock())


def _eligible_receipt(work, db, gap, expected_lease, now, *, research=False):
    try:
        authority = desk.authority(work)
    except desk.DeskError:
        raise Ineligible('preparation is in standby') from None
    if desk._latched_stop(db):
        raise Ineligible(desk._STOPPED)
    if expected_lease is not None and not db.execute('SELECT 1 FROM intake WHERE armed=1').fetchone():
        raise Ineligible('intake is disarmed')
    row = db.execute("""
        SELECT l.id,l.receipt FROM lease l
         WHERE l.gap=? AND l.closed IS NULL AND l.expiry>?
           AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
           AND NOT EXISTS(SELECT 1 FROM dispatched d WHERE d.lease=l.id)
           AND NOT EXISTS(SELECT 1 FROM release_queue q WHERE q.lease=l.id)
           AND NOT EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL)
    """, (gap, now)).fetchone()
    if (row is None or row['id'] in authority['retired']
            or (expected_lease is not None and row['id'] != expected_lease)):
        raise Ineligible('expected the same live, undispatched lease with no queued or pending action')
    if research != (lifecycle._research_binding(db, row['id']) is not None):
        raise Ineligible('Research grants require their exact receipt and cannot prepare a Worker')
    if desk._has_lead_jobs(db) and db.execute('SELECT 1 FROM lead_job WHERE lease=?', (row['id'],)).fetchone():
        raise Ineligible('this lease already has a prepared binding; reconcile and reuse it')
    return row['id'], row['receipt']


def _queue_undispatched_other(work, gap, token, clock, *, receipt=None):
    _guard_stop(work)
    with desk._local_writer(work) as db:
        now = clock()
        _, current_receipt = _eligible_receipt(work, db, gap, token, now)
        if receipt is not None and current_receipt != receipt:
            raise Ineligible('the exact posted receipt changed during preparation')
        if native_dispatch._has_table(db) and db.execute(
                'SELECT 1 FROM native_dispatch WHERE lease=?', (token,)).fetchone():
            raise Ineligible('this lease has a native dispatch claim; reconcile before release')
        # The held gap is unique and was resolved to the exact token in this write transaction.
        desk._queue_release(db, gap, 'other', None, now)


def _queue_import_blocked(work, gap, token, clock, ref, receipt):
    # Absence is not monotonic. Fence the short decision against a local
    # accepted-ref update; do not hold this lock during a network call.
    with os.fdopen(os.open(work / 'upstream-fetch.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                           0o600), 'ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Ineligible('accepted pin is being refreshed; re-evaluate before release') from None
        current = desk.upstream.accepted(work)
        if current is None:
            raise ValueError('current accepted pin unavailable')
        if current.sha != ref or current.stopped:
            raise Ineligible('accepted pin changed or stopped; re-evaluate before release')
        desk.require_unfenced_publication(work, gap)
        _queue_undispatched_other(work, gap, token, clock, receipt=receipt)


def _checkout(base, tree, ref, gap, remaining):
    sparse = only_core_imports(gap['imports'])
    args = ['git', '-C', base, 'worktree', 'add', '--quiet', '--detach']
    if sparse:
        args.append('--no-checkout')
    quiet = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'check': True}
    subprocess.run([*args, tree, ref], timeout=remaining(), **quiet)
    if sparse:
        git = ['git', '-C', tree]
        patterns = f"/*\n!/lean/PEqualNP/Outside/*\n/{gap['file']}\n"
        subprocess.run([*git, 'sparse-checkout', 'set', '--no-cone', '--stdin'],
                       input=patterns.encode(), timeout=remaining(), **quiet)
        subprocess.run([*git, 'read-tree', '-m', '-u', ref], timeout=remaining(), **quiet)
    return 'sparse' if sparse else 'full'


def _fetch_pin(timeout):
    command = ['bash', ROOT / 'proof.sh', 'fetch']
    with subprocess.Popen(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as child:
        try:
            stdout, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Killing bash alone can leave its flock waiter alive and able to
            # acquire the shared lock after this preparation already failed.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, output=stdout)
    ref = stdout.strip()
    if not lifecycle.BASE_SHA.fullmatch(ref):
        raise ValueError('fetch did not return an exact accepted SHA')
    return ref


def _prepare_files(work, run, ref, receipt, evidence, frontier_notes, *, batch_pin=None):
    receipt_fd = receipt.fileno()
    receipt_path = f'/proc/self/fd/{receipt_fd}'
    # Child diagnostics can contain credential-bearing URLs or receipt data.
    quiet = subprocess.DEVNULL
    base = work / 'proofs'
    started = time.monotonic()
    deadline = started + PREPARE_TIMEOUT
    phases = {}

    def remaining():
        return max(0, deadline - time.monotonic())

    def timed(name, fn, *args, **kwargs):
        start = time.monotonic()
        try:
            return fn(*args, **kwargs)
        except Ineligible:
            raise
        except PREPARATION_ERRORS as exc:
            raise _fault(run, name, exc) from exc
        finally:
            phases[name] = round(time.monotonic() - start, 3)

    if ref is None:
        ref = timed('fetch', _fetch_pin, remaining()) if batch_pin is None else batch_pin(remaining, timed)
    _guard_stop(work)
    report = run / 'race-dispatch.json'
    with report.open('wb') as out:
        timed('race', subprocess.run, [sys.executable, ROOT / 'race.py', '--ref', ref, '--receipt', receipt_path,
                                       '--listed-imports'],
              stdout=out, stderr=quiet, pass_fds=(receipt_fd,), check=True, timeout=remaining())
    preflight = json.loads(report.read_bytes())
    if not preflight['present'] and not preflight.get('blocked_imports'):
        posted, _ = receipt_fields(Path(receipt_path))
        tree = run / 'tree'
        phases['workspace'] = timed('checkout', _checkout, base, tree, ref, posted, remaining)
        timed('attach', subprocess.run, ['bash', ROOT / 'proof.sh', 'attach'], stdout=quiet, stderr=quiet,
              env={**os.environ, 'PNP_TREE': str(tree)}, check=True, timeout=remaining())
        (run / 'scratch').mkdir()
        command = [sys.executable, ROOT / 'brief.py', '--checkout', base, '--ref', ref, '--receipt', receipt_path,
                   '--declaration-cache', work / 'brief-declarations.sqlite3']
        if evidence is not None:
            command.extend(['--evidence', evidence])
        for note_id in frontier_notes:
            command.extend(['--frontier-note', str(note_id)])
        with (run / 'brief.md').open('wb') as out:
            timed('brief', subprocess.run, command, stdout=out, stderr=quiet, pass_fds=(receipt_fd,),
                  check=True, timeout=remaining())
    phases['total'] = round(time.monotonic() - started, 3)
    (run / 'prepare-timings.json').write_text(json.dumps(phases, indent=2) + '\n')
    return ref, preflight


def _research_pin_state(work, current, row):
    """Classify only an exact canonical target at a trusted accepted commit."""
    pin = row['proof_pin']
    path, _ = research_signal.target_names(row['unit'])
    try:
        base = desk.upstream._base(work)
        if base is None or not research_signal._pin_accepted(base, current, pin):
            return None
        if pin != current and not research_signal._unlanded(base, pin, path):
            return None
        entry = research_signal._local_git(base, 'ls-tree', '-z', '--full-tree', current, '--', path)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if not entry:
        return 'unlanded'
    metadata, _, name = entry.partition(b'\t')
    fields = metadata.split(b' ')
    if (name == path.encode('ascii') + b'\0' and len(fields) == 3
            and fields[0] in (b'100644', b'100755') and fields[1] == b'blob'
            and desk.upstream.SHA.fullmatch(fields[2] + b'\n')):
        # If it was already present at the proof pin, this receipt was stale.
        return 'landed' if pin != current else None
    return None


def _commit_research(work, gap, lease, receipt, expected, clock, job=None):
    with desk._local_writer(work) as db:
        now = clock()
        _, current = _eligible_receipt(work, db, gap, lease, now, research=True)
        authority = desk.require_unfenced_publication(work, gap)
        binding = lifecycle._research_binding(db, lease)
        if (current != receipt or tuple(binding) != expected or lease in authority['retired']
                or desk._native_phase(db, lease) is not None
                or db.execute("SELECT 1 FROM request WHERE outcome IS NULL AND gap=? AND lease IS NULL",
                              (gap,)).fetchone()):
            raise Ineligible('Research grant binding changed or is fenced')
        if job is None:
            desk._queue_release(db, gap, 'other', None, now)
        else:
            run, pin, marker, source, source_sha = job
            db.execute(lifecycle.SCHEMA)
            db.execute("""INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,submitted_at,source,source_sha)
                          VALUES(?,?,?,?,'queued',1,?,?,?)""",
                       (lease, marker, str(run), pin, now, source, source_sha))


def prepare_research(gap, *, expected_lease, work=WORK, clock=time.time):
    """Install the exact admitted Research bytes directly into Main's checker queue."""
    _guard_stop(work)
    if not desk.valid_gap(gap) or not desk.uuid_ok(expected_lease):
        raise Ineligible('expected an exact Research lease identity')
    with lifecycle._reader(work) as db:
        if db is None:
            raise Ineligible('no admitted Research lease')
        lease, receipt = _eligible_receipt(work, db, gap, expected_lease, clock(), research=True)
        binding = lifecycle._research_binding(db, lease)
        if not lifecycle._research_receipt(binding, gap, receipt):
            raise Ineligible('Research grant binding does not match the posted receipt')
        expected = tuple(binding)
        signal = binding['signal']
    posted = lifecycle._posted({'gap': gap, 'lease': lease, 'receipt': receipt})
    desk._selected_take(posted, None, desk.HANDLE, empty=False)
    artifact = research_signal.artifact(work, signal)
    if artifact is None:
        raise Ineligible('exact Research artifact is missing or invalid')
    row, source = artifact
    header = research_signal.canonical(row)
    if header != binding['header'] or not research_signal.matches_grant(row, posted):
        raise Ineligible('exact Research artifact no longer matches the grant')

    publication_verified = True
    try:
        prior = own_publication.find_open(work, receipt)
    except own_publication.Unverified:
        prior = None  # As for ordinary candidates, recheck before any fork effect.
        publication_verified = False

    # The accepted ref and its STOP entry are checked under the same local
    # fence used by proof.sh and upstream refresh, but not the desk writer.
    with os.fdopen(os.open(work / 'upstream-fetch.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                           0o600), 'ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Ineligible('accepted pin is being refreshed; re-evaluate Research preparation') from None
        current = desk.upstream.accepted(work)
        if current is None:
            raise Ineligible('current accepted pin unavailable')
        if current.stopped:
            desk._observe_stop(work, current)
            raise Ineligible(desk._STOPPED)
        pin_state = _research_pin_state(work, current.sha, row)
        if pin_state is None:
            raise Ineligible('exact Research artifact no longer matches an eligible pin')
        release = None
        if pin_state == 'landed':
            if not publication_verified:
                raise Ineligible('cannot release landed Research target with unverified publication')
            release = 'research-landed-release'
        elif prior is not None:
            release = 'research-pr-release'
        if release is not None:
            _commit_research(work, gap, lease, receipt, expected, clock)
            return {'state': release}

        pin, source_sha = row['proof_pin'], row['source_sha256']
        marker = lifecycle._research_marker(lease, header, pin, source_sha, receipt)
        runs = work.resolve(strict=True) / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        with lifecycle._directory(runs):
            run = Path(tempfile.mkdtemp(prefix=f'{gap}-{int(clock())}-research-', dir=runs))
        try:
            _commit_research(work, gap, lease, receipt, expected, clock,
                             job=(run, pin, marker, source, source_sha))
        except BaseException:
            try:
                run.rmdir()
            except OSError:
                pass
            raise
    return {'state': 'research-queued'}


def prepare(gap, ref, evidence, frontier_notes=(), *, expected_lease=None, work=WORK, clock=time.time,
            batch_pin=None):
    """Prepare under the caller's ownership lock; watcher calls require armed intake."""
    if not desk.valid_gap(gap):
        raise ValueError('invalid gap ID')
    token, receipt_data = _current_receipt(work, gap, expected_lease, clock)
    runs = work / 'runs'
    runs.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=f'{gap}-{int(clock())}-', dir=runs))
    phase = 'receipt'
    try:
        # An anonymous receipt pins these exact bytes across subprocesses,
        # including a same-gap reoffer; it is never retained in a run.
        with tempfile.TemporaryFile(dir=work / 'desk') as receipt:
            receipt.write(receipt_data)
            receipt.seek(0)
            posted, receipt_token = receipt_fields(Path(f'/proc/self/fd/{receipt.fileno()}'))
            if posted['id'] != gap or receipt_token != token:
                raise ValueError('receipt does not match the admitted generation')
            level = posted.get('level')
            if level not in ('warmup', 'solid', 'hard', 'open'):
                level = 'not posted'
            phase = 'workspace'
            note = run / 'work.md'
            note.write_text(f'# {gap}\n\nPosted level: {level}. Preparation started; no lead dispatched.\n')
            if expected_lease is not None:
                phase = 'own_pr'
                try:
                    prior = own_publication.find_open(work, receipt_data)
                except own_publication.Unverified:
                    # Unknown is not a closeout. Recheck before any new fork effect.
                    prior = None
                if prior is not None:
                    desk.require_unfenced_publication(work, gap)
                    prior_evidence = prior.evidence()
                    (run / 'own-pr-preflight.json').write_text(json.dumps(prior_evidence, indent=2) + '\n')
                    note.write_text(f'# {gap}\n\nExact prior own PR #{prior.pr} remains open; do not dispatch. '
                                    '[Head and blob](own-pr-preflight.json).\n')
                    _queue_undispatched_other(work, gap, token, clock)
                    return {'gap': gap, 'run': str(run), 'state': 'own-pr-queued', **prior_evidence}
            phase = 'workspace'
            ref, preflight = _prepare_files(work, run, ref, receipt, evidence, frontier_notes, batch_pin=batch_pin)
        phase = 'bind'
        present = preflight['present']
        if not present and preflight.get('blocked_imports'):
            phase = 'canonical_import'
            note.write_text(f'# {gap}\n\nAccepted pin: `{ref}`. The posted imports name files that are not plain '
                            'files at this pin. No lead dispatched and no proof verdict. '
                            '[Import preflight](race-dispatch.json).\n')
            if expected_lease is not None:
                _queue_import_blocked(work, gap, token, clock, ref, receipt_data)
            return {'gap': gap, 'run': str(run), 'ref': ref, 'state': 'import-blocked'}
        if not present or expected_lease is None:
            current_token, _ = _current_receipt(work, gap, expected_lease, clock)
            if current_token != token:
                raise Ineligible('lease identity changed during preparation; reconcile before dispatch')
        note.write_text(f'# {gap}\n\nPosted level: {level}. Accepted pin: `{ref}`. '
                        '[Race preflight](race-dispatch.json).\n\n' + (
                            'Exact assigned path is already present; reconcile, do not dispatch.\n' if present else
                            '[Exact brief](brief.md), `tree/`, `scratch/`. Prepared; lead not yet dispatched.\n'))
        if present and expected_lease is not None:
            phase = 'settle'
            _queue_undispatched_other(work, gap, token, clock)
        result = {'gap': gap, 'run': str(run), 'ref': ref, 'state': 'settled' if present else 'ready'}
        if not present:
            _guard_stop(work)
            # In production, let issue sample wall time under its write transaction.
            lifecycle.issue(work, gap, token, run, ref, now=None if clock is time.time else clock())
            result['completion'] = True
            try:
                prepare_frontier_grant(work / 'frontier', posted, ref, token)
            except (OSError, ValueError):
                pass  # Optional; neither lease nor readiness state.
    except Ineligible:
        raise
    except PREPARATION_ERRORS as exc:
        raise _fault(run, phase, exc) from exc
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
        with ownership(WORK):
            result = prepare(args.gap, args.ref, args.evidence, args.frontier_note)
    except Ineligible as exc:
        parser.exit(1, f'prepare: {exc}\n')
    except PreparationFault as exc:
        parser.exit(1, f'prepare: {exc} at {exc.run}\n')
    except desk.DeskError as exc:
        parser.exit(1, f'prepare: {exc}\n')
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, 'prepare: invalid input or private state I/O failure\n')
    print(json.dumps(result))
    return 3 if result['state'] in ('settled', 'import-blocked') else 0


if __name__ == '__main__':
    raise SystemExit(main())
