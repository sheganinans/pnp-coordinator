"""Read one optional, unchecked draft flag from existing reoffer carryover."""
from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import stat
import time

import desk
import lifecycle

MARKER = b'Draft salvage: '
NOTE_BYTES = 8192
LOG_BYTES = 512 * 1024
NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
FIELDS = {'candidate', 'candidate_sha256', 'log', 'log_sha256', 'verdict', 'last_command',
          'component_log', 'component_log_sha256', 'checked_components', 'next_check'}
TARGET_FIELDS = ('id', 'file', 'module', 'statement', 'imports')


def _read(directory, name, limit, *, prefix=False):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                           dir_fd=directory), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o111 or (not prefix and info.st_size > limit):
            return None
        data = f.read(limit if prefix else limit + 1)
    return data if data and len(data) <= limit else None


def _flag(work, prior, current_secret):
    work, prior_run = lifecycle._run_paths(work, prior['run'])
    with (lifecycle._directory(work) as root, lifecycle._directory('runs', root) as runs,
          lifecycle._directory(prior_run.name, runs) as run):
        note = _read(run, 'work.md', NOTE_BYTES, prefix=True)
        if not note:
            return None
        lines = [line for line in note.split(b'\n')[:-1] if line.startswith(MARKER)]
        if len(lines) != 1:
            return None
        record = json.loads(lines[0][len(MARKER):])
        if not isinstance(record, dict) or record.keys() != FIELDS or not all(
                isinstance(value, str) and value.strip() and value.isprintable()
                and len(value.encode()) <= 384 and current_secret not in value and prior['lease'] not in value
                and not lifecycle.UUID.search(value) for value in record.values()):
            return None
        if (record['verdict'] not in ('diagnostic-passed', 'diagnostic-failed', 'interrupted', 'no-verdict')
                or not NAME.fullmatch(record['candidate']) or not record['candidate'].endswith('.lean')
                or not all(NAME.fullmatch(record[key]) and record[key].endswith('.log')
                           for key in ('log', 'component_log'))):
            return None
        with lifecycle._directory('scratch', run) as scratch:
            for field, limit in (('candidate', lifecycle.MAX_SOURCE), ('log', LOG_BYTES), ('component_log', LOG_BYTES)):
                digest = record[field + '_sha256']
                if not re.fullmatch(r'[0-9a-f]{64}', digest):
                    return None
                data = _read(scratch, record[field], limit)
                if data is None or hashlib.sha256(data).hexdigest() != digest:
                    return None
    if (not lifecycle.BASE_SHA.fullmatch(prior['base']) or not NAME.fullmatch(prior_run.name)
            or lifecycle.UUID.search(prior_run.name) or current_secret in prior_run.name):
        return None
    return {'run': prior_run.name, 'base': prior['base'], **record}


def current_hint(work, gap, current_secret, *, now=None):
    """Exact statement/imports/mode, unresolved historical run, bounded local reads only."""
    if 'search_assignment' in gap or gap.get('shard_spec'):
        return None
    now = time.time() if now is None else now
    deadline = time.monotonic() + 0.05
    try:
        with closing(sqlite3.connect((work / 'desk' / 'state.sqlite3').resolve().as_uri() + '?mode=ro',
                                     uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 100)
            rows = db.execute('''SELECT j.run,j.base,j.ready,j.commit_sha,j.pr,j.phase,j.source_sha,
                                         l.id AS lease,l.gap,l.receipt,l.closed,l.expiry,
                                         EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL) AS pending
                                    FROM lease l JOIN lead_job j ON j.lease=l.id
                                   WHERE l.gap=? AND l.id<>?
                                   ORDER BY l.expiry DESC LIMIT 7''', (gap['id'], current_secret)).fetchall()
            if not rows or len(rows) > 6:
                return None  # A truncated history cannot rule out a settled candidate.
            # Checked proof-of handoff is separate from optional unchecked carryover.
            if (db.execute("SELECT 1 FROM sqlite_master WHERE name='opportunity_intent'").fetchone()
                    and db.execute('SELECT 1 FROM opportunity_intent WHERE granted_lease=? AND stage IS NOT NULL',
                                   (current_secret,)).fetchone()):
                return None
        eligible = []
        for row in rows:
            receipt = lifecycle._posted(row)
            posted = receipt['gap']
            if (posted.get('shard_spec') or receipt.get('shard') is not None or receipt.get('shards') is not None
                    or posted.get('kind', 'check') != gap.get('kind', 'check')
                    or any(posted.get(key) != gap[key] for key in TARGET_FIELDS)):
                continue
            if (row['ready'] is not None or row['commit_sha'] is not None or row['pr'] is not None
                    or row['phase'] == 'submitted' or row['closed'] in ('submitted', 'reduced')):
                return None
            if (row['phase'] in ('release', 'working') and row['source_sha'] is None and not row['pending']
                    and (row['closed'] is not None or row['expiry'] <= now)):
                eligible.append(row)
        for row in eligible:
            if time.monotonic() >= deadline:
                return None
            try:
                flag = _flag(work, row, current_secret)
            except (OSError, ValueError, RecursionError, desk.DeskError):
                continue
            if flag is not None and time.monotonic() < deadline:
                return flag
    except (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error, desk.DeskError):
        pass  # Missing, malformed, busy or stale history never gates a brief.
    return None
