"""Select reviewed hints for exact live native proof runs; never write or contact the desk."""
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

import brief
import desk
import lifecycle
import native_dispatch


def _running(work, session, now):
    path = work / 'desk/state.sqlite3'
    retired = lifecycle._authorization(work)
    if retired is None or not path.is_file() or desk._observed_stop(work):
        return {}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if not native_dispatch._has_table(db) or not lifecycle._has_table(db) or desk._latched_stop(db):
            return {}
        rows = db.execute('SELECT ' + lifecycle.JOB_FIELDS + ', n.attempt, n.job, n.agent ' + lifecycle.JOB_FROM + '''
            JOIN native_dispatch n ON n.lease=j.lease AND n.run=j.run AND n.ref=j.base
            WHERE n.session=? AND n.phase='dispatched' AND j.phase='working' AND l.closed IS NULL AND l.expiry>?
        ''', (session, now))
        return {row['attempt']: row for row in rows if lifecycle._live_worker(row, now, retired)}


def _snapshot(work, session, clock):
    # A grant or dispatch commit can overlap these optional, read-only scans.
    # Reopen the read snapshot so the writer can finish a hot rollback.
    for attempt in range(4):
        try:
            return _running(work, session, clock())
        except sqlite3.OperationalError as exc:
            code = exc.sqlite_errorcode
            if (attempt == 3 or (code != sqlite3.SQLITE_READONLY_ROLLBACK
                                 and (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))):
                raise
            time.sleep(0.05)


def _hints(work, row):
    gap, secret = brief._receipt_fields(lifecycle._posted(row))
    if not brief._allows_automatic_cards(gap):
        return []
    _, run = lifecycle._run_paths(work, row['run'])
    pin = row['base']
    if not lifecycle.BASE_SHA.fullmatch(pin):
        return []
    with lifecycle._directory(run) as directory:
        with os.fdopen(os.open('brief.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)) as handoff:
            text = handoff.read(128 * 1024)
    already = set(re.findall(r'^### Frontier note (\d+)$', text, re.M))
    notes, ids, _ = brief._reviewed_notes((), secret, gap['id'], brief.digest(gap['statement'].encode()),
                                          automatic=True, root=work / 'frontier')
    ids = [ident for ident in ids if ident in notes and str(ident) not in already]
    if not ids:
        return []
    paths = sorted({path for ident in ids for _, path, _ in notes[ident].anchors})
    repo = work / 'proofs'
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_NO_REPLACE_OBJECTS='1')
    tree = subprocess.check_output(['git', '-C', str(repo), '--literal-pathspecs', 'ls-tree', '-z', pin, '--', *paths],
                                   env=env, timeout=0.75, stderr=subprocess.DEVNULL)
    blobs = {}
    for entry in tree.split(b'\0'):
        if entry:
            meta, path = entry.split(b'\t', 1)
            mode, kind, blob = meta.split()
            if kind == b'blob' and mode in (b'100644', b'100755'):
                blobs[os.fsdecode(path)] = blob.decode('ascii')
    compatible, _ = brief._compatible_cards(repo, pin, ids, notes, blobs, 4)
    return [dict(note=str(ident), body='\n\n'.join(brief._frontier_section([ident], notes, blobs)[1:]))
            for ident in compatible]


def collect(work, session, *, clock=time.time):
    selected = {}
    for attempt, row in _snapshot(work, session, clock).items():
        try:
            hints = _hints(work, row)
        except (OSError, ValueError, subprocess.SubprocessError, desk.DeskError):
            continue  # One optional hint must not delay another run.
        if hints:
            selected[attempt] = hints
    if not selected:
        return []
    # Recheck exact generation after local Git reads. Omp checks the process-local job before delivery.
    return [dict(run=row['run'], attempt=attempt, job=row['job'], agent=row['agent'],
                 expiry=row['expiry'], hints=selected[attempt])
            for attempt, row in _snapshot(work, session, clock).items() if attempt in selected]


if __name__ == '__main__':
    try:
        print(json.dumps(collect(desk.WORK, sys.argv[1])))
    except (OSError, sqlite3.Error, desk.DeskError):
        sys.exit('exact proof hints temporarily unavailable')
