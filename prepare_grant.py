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

import cut_grant
import desk
import lifecycle
import named_intent
import prune_headroom
from brief import _receipt_fields, add_frontier_note_argument, fence, only_core_imports, receipt_fields
from frontier_grants import publish as prepare_frontier_grant

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
PREPARE_TIMEOUT = 120


class Ineligible(ValueError):
    """The exact generation is no longer eligible for preparation."""


class PreparationFault(Exception):
    def __init__(self, run):
        self.run = run
        super().__init__('preparation failed; incomplete run retained')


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
        """, (gap, clock())).fetchone()
        if (row is None or row['id'] in authority['retired']
                or (expected_lease is not None and row['id'] != expected_lease)):
            raise Ineligible('expected the same live, undispatched lease with no queued or pending action')
        if desk._has_lead_jobs(db) and db.execute('SELECT 1 FROM lead_job WHERE lease=?', (row['id'],)).fetchone():
            raise Ineligible('this lease already has a prepared binding; reconcile and reuse it')
        return row['id'], row['receipt'], desk.grant_selector(db, gap, row['id'])


def _checkout(base, tree, ref, gap, remaining):
    sparse = only_core_imports(gap['imports'])
    args = ['git', '-C', base, 'worktree', 'add', '--quiet', '--detach']
    if sparse:
        args.append('--no-checkout')
    quiet = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'check': True}
    subprocess.run([*args, tree, ref], timeout=remaining(), **quiet)
    if sparse:
        git = ['git', '-C', tree]
        patterns = "/*\n!/lean/PEqualNP/Outside/*\n"
        if 'file' in gap:
            patterns += f"/{gap['file']}\n"
        subprocess.run([*git, 'sparse-checkout', 'set', '--no-cone', '--stdin'],
                       input=patterns.encode(), timeout=remaining(), **quiet)
        subprocess.run([*git, 'read-tree', '-m', '-u', ref], timeout=remaining(), **quiet)
    if gap.get('kind') == 'value':
        (tree / 'lean/PEqualNP/Outside').mkdir(parents=True, exist_ok=True)
    return 'sparse' if sparse else 'full'


def _prepare_files(work, run, ref, receipt, evidence, frontier_notes, *, observation, cut=False, search=False):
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
        finally:
            phases[name] = round(time.monotonic() - start, 3)
            observation.sample(name)

    if ref is None:
        ref = timed('fetch', subprocess.check_output, ['bash', ROOT / 'proof.sh', 'fetch'],
                    text=True, stderr=quiet, timeout=remaining()).strip()
    _guard_stop(work)
    report = run / 'race-dispatch.json'
    with report.open('wb') as out:
        timed('race', subprocess.run, [sys.executable, ROOT / 'race.py', '--ref', ref, '--receipt', receipt_path],
              stdout=out, stderr=quiet, pass_fds=(receipt_fd,), check=True, timeout=remaining())
    present = json.loads(report.read_bytes())['present']
    if not present:
        posted, lease = receipt_fields(Path(receipt_path))
        tree = run / 'tree'
        phases['workspace'] = timed('checkout', _checkout, base, tree, ref, posted, remaining)
        timed('attach', subprocess.run, ['bash', ROOT / 'proof.sh', 'attach'], stdout=quiet, stderr=quiet,
              env={**os.environ, 'PNP_TREE': str(tree)}, check=True, timeout=remaining())
        (run / 'scratch').mkdir()
        command = [sys.executable, ROOT / 'brief.py', '--checkout', base, '--ref', ref, '--receipt', receipt_path,
                   '--declaration-cache', work / 'brief-declarations.sqlite3', '--reoffer-work', work]
        if evidence is not None:
            command.extend(['--evidence', evidence])
        if cut:
            command.append('--cut-brief')
        elif search:
            command.append('--search-witness-brief')
        elif posted.get('kind') != 'value':
            for note_id in frontier_notes:
                command.extend(['--frontier-note', str(note_id)])
        with (run / 'brief.md').open('wb') as out:
            timed('brief', subprocess.run, command, stdout=out, stderr=quiet, pass_fds=(receipt_fd,),
                  check=True, timeout=remaining())
            try:
                transfer = named_intent.for_grant(work, posted, lease, run / 'scratch')
            except (desk.DeskError, OSError, ValueError, sqlite3.Error):
                transfer = ('Checked recovery could not be verified against this generation. '
                            'No archived bytes are authorized; use the assignment and normal checker.')
            if transfer:
                out.write(('\n## Checked proof recovery\n\n' + fence(transfer) + '\n').encode())
            else:
                try:
                    note = named_intent.finding(work, posted, ref)
                except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError):
                    note = None  # Optional advice cannot block preparation.
                if note:
                    out.write(('\n## Independent method finding\n\n' + fence(note) + '\n').encode())
    phases['total'] = round(time.monotonic() - started, 3)
    (run / 'prepare-timings.json').write_text(json.dumps(phases, indent=2) + '\n')
    return ref, present


def prepare(gap, ref, evidence, frontier_notes=(), *, expected_lease=None, work=WORK, clock=time.time):
    """Prepare under the caller's ownership lock; watcher calls require armed intake."""
    if not desk.valid_gap(gap):
        raise ValueError('invalid gap ID')
    token, receipt_data, selector = _current_receipt(work, gap, expected_lease, clock)
    runs = work / 'runs'
    runs.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=f'{gap}-{int(clock())}-', dir=runs))
    try:
        raw = json.loads(receipt_data)
        cut = selector == 'cut' or cut_grant.is_cut(raw)
        search = selector == 'search' or raw['gap'].get('kind') == 'search'
        stream = None
        if cut:
            canonical = cut_grant.bind(receipt_data)
            if selector == 'search':
                raise ValueError('search selector returned a cut assignment')
            stream = lifecycle.stream_binding('cut', receipt_data, canonical)
            raw['gap'] = canonical
        posted, receipt_token = _receipt_fields(raw)
        if posted['id'] != gap or receipt_token != token:
            raise ValueError('receipt does not match the admitted generation')
        refute_binding = None
        prepared_data = receipt_data
        if cut:
            prepared_data = json.dumps(raw).encode()
        elif search:
            if 'search_assignment' not in posted:
                raise ValueError('search selector returned no exact shard assignment')
            row_digest = desk.upstream.observe_search(posted)
            stream = lifecycle.stream_binding('search', receipt_data, row_digest)
            raw['gap']['kind'] = 'check'
            prepared_data = json.dumps(raw).encode()
        if raw['gap'].get('kind') == 'refute':
            refute_binding = desk.upstream.observe_refute(receipt_data)
            if refute_binding.mode != 'check':
                raise ValueError('authoritative checker mode conflicts with the refute intake contract')
            # Project only anonymous preparation bytes; bind the original receipt at issue.
            raw['gap']['kind'] = 'check'
            raw['gap'].pop('reductions', None)
            posted = {**posted, 'kind': 'check', 'reductions': False}
            prepared_data = json.dumps(raw).encode()
        with tempfile.TemporaryFile(dir=work / 'desk') as receipt:
            receipt.write(prepared_data)
            receipt.seek(0)
            level = posted.get('level')
            if level not in ('warmup', 'solid', 'hard', 'open'):
                level = 'not posted'
            note = run / 'work.md'
            note.write_text(f'# {gap}\n\nPosted level: {level}. Preparation started; no lead dispatched.\n')
            observation = prune_headroom.Observation(work, 'prepare', 'before_files')
            try:
                ref, present = _prepare_files(work, run, ref, receipt, evidence, frontier_notes,
                                              observation=observation, cut=cut, search=search)
            finally:
                observation.sample('files_exit')
                observation.record()
        current_token, current_data, current_selector = _current_receipt(work, gap, expected_lease, clock)
        if (current_token, current_data, current_selector) != (token, receipt_data, selector):
            raise Ineligible('lease identity changed during preparation; reconcile before dispatch')
        note.write_text(f'# {gap}\n\nPosted level: {level}. Accepted pin: `{ref}`. '
                        '[Race preflight](race-dispatch.json).\n\n' + (
                            'Exact assigned path is already present; reconcile, do not dispatch.\n' if present else
                            '[Exact brief](brief.md), `tree/`, `scratch/`. Prepared; lead not yet dispatched.\n'))
        result = {'gap': gap, 'run': str(run), 'ref': ref, 'state': 'settled' if present else 'ready'}
        if not present:
            _guard_stop(work)
            # In production, let issue sample wall time under its write transaction.
            lifecycle.issue(work, gap, token, run, ref, now=None if clock is time.time else clock(),
                            refute_binding=refute_binding, stream=stream)
            result['completion'] = True
            if posted.get('kind') != 'value' and stream is None:
                try:
                    prepare_frontier_grant(work / 'frontier', posted, ref, token)
                except (OSError, ValueError):
                    pass  # Optional; neither lease nor readiness state.
    except Ineligible:
        raise
    except (OSError, ValueError, desk.DeskError, sqlite3.Error, subprocess.SubprocessError, KeyError) as exc:
        raise PreparationFault(run) from exc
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
        parser.exit(1, f'prepare: incomplete run retained at {exc.run}\n')
    except desk.DeskError as exc:
        parser.exit(1, f'prepare: {exc}\n')
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, 'prepare: invalid input or private state I/O failure\n')
    print(json.dumps(result))
    return 3 if result['state'] == 'settled' else 0


if __name__ == '__main__':
    raise SystemExit(main())
