"""Best-effort, point-in-time space evidence from existing operational boundaries."""
from contextlib import closing
import os
import sqlite3
import stat
import time


STATE = 'run-headroom.sqlite3'
SCOPES = ('pruner', 'prepare', 'check')
FAULTS = (OSError, sqlite3.Error, ValueError, OverflowError)
SCHEMA = '''CREATE TABLE IF NOT EXISTS observations (
    scope TEXT PRIMARY KEY CHECK(scope IN ('pruner','prepare','check')),
    filesystem TEXT NOT NULL, samples INTEGER NOT NULL, comparisons INTEGER NOT NULL,
    last_sample_at REAL NOT NULL,
    low_bytes INTEGER NOT NULL, low_stage TEXT NOT NULL, low_at REAL NOT NULL,
    drop_bytes INTEGER, drop_stage TEXT, drop_at REAL
) WITHOUT ROWID'''


def _space(work):
    info = os.statvfs(work)
    return (str(info.f_fsid), info.f_bavail * info.f_frsize,
            info.f_favail if info.f_files > 0 and info.f_favail >= 0 else None, time.time())


def _connect(work, *, write=False):
    path = work / STATE
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if not write:
            raise
        path.touch(mode=0o600, exist_ok=False)
    else:
        if not stat.S_ISREG(mode):
            raise ValueError('expected a regular headroom database')
    return sqlite3.connect(path.absolute().as_uri() + ('?mode=rw' if write else '?mode=ro'),
                           uri=True, timeout=0)


class Observation:
    def __init__(self, work, scope, stage):
        self.work, self.scope = work, scope
        self.baseline = self.filesystem = self.low = self.drop = None
        self.samples = self.comparisons = 0
        self.baseline = self.sample(stage)

    def sample(self, stage):
        try:
            filesystem, available, _, at = _space(self.work)
        except FAULTS:
            return None
        if self.filesystem is None:
            self.filesystem = filesystem
        elif self.filesystem != filesystem:
            return None  # Do not compare space across filesystems mid-operation.
        self.last_sample_at = at
        self.samples += 1
        if self.low is None or available < self.low[0]:
            self.low = available, stage, at
        if self.baseline is not None:
            self.comparisons += 1
            drop = max(0, self.baseline - available)
            if self.drop is None or drop > self.drop[0]:
                self.drop = drop, stage, at
        return available

    def record(self):
        low = self.low
        if low is None:
            return
        # Never wait on observation DB contention or take the pruning cursor/desk locks.
        try:
            with closing(_connect(self.work, write=True)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(SCHEMA)
                previous = db.execute('SELECT samples,comparisons,last_sample_at,low_bytes,low_stage,low_at,'
                                      'drop_bytes,drop_stage,drop_at FROM observations WHERE scope=? AND filesystem=?',
                                      (self.scope, self.filesystem)).fetchone()
                samples, comparisons, last = self.samples, self.comparisons, self.last_sample_at
                drop = self.drop or (None, None, None)
                if previous is not None:
                    samples += previous[0]
                    comparisons += previous[1]
                    last = max(last, previous[2])
                    if previous[3] <= low[0]:
                        low = previous[3:6]
                    if previous[6] is not None and (drop[0] is None or previous[6] >= drop[0]):
                        drop = previous[6:9]
                db.execute('INSERT OR REPLACE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           (self.scope, self.filesystem, samples, comparisons, last, *low, *drop))
        except FAULTS:
            pass  # An unavailable sample store cannot gate work or change its outcome.


def _point(size, stage, at):
    return None if size is None else {'bytes': size, 'stage': stage, 'observed_at': at}


def status(work):
    """Read live availability and bounded aggregate history, without creating any state."""
    current = low = remaining = None
    history = dict.fromkeys(SCOPES)
    advisory = 'availability_unknown'
    try:
        filesystem, available, inodes, at = _space(work)
    except FAULTS:
        pass
    else:
        current = {'available_bytes': available, 'available_inodes': inodes, 'observed_at': at}
        try:
            with closing(_connect(work)) as db:
                rows = db.execute('SELECT scope,samples,comparisons,last_sample_at,low_bytes,low_stage,low_at,'
                                  'drop_bytes,drop_stage,drop_at FROM observations WHERE filesystem=?',
                                  (filesystem,)).fetchall()
        except FAULTS:
            rows = ()
        lowest = min(rows, key=lambda row: row[4], default=None)
        if lowest is not None:
            low = _point(*lowest[4:7])
        drops = [row[7] for row in rows if row[0] in ('prepare', 'check') and row[7] is not None]
        for scope, samples, comparisons, last, *points in rows:
            history[scope] = {'samples': samples, 'comparisons': comparisons, 'last_sample_at': last,
                              'low_water': _point(*points[:3]), 'largest_net_drop': _point(*points[3:])}
        if drops:
            remaining = available - max(drops)
        if available == 0 or inodes == 0:
            advisory = 'inspect_now_filesystem_exhausted'
        elif remaining is None:
            advisory = 'drop_evidence_unknown'
        elif remaining <= 0:
            advisory = 'inspect_now_at_or_below_observed_drop'
        else:
            advisory = 'above_observed_drop_not_a_safety_margin'
    return {'current': current, 'low_water': low, 'history': history,
            'bytes_after_largest_observed_net_drop': remaining, 'advisory': advisory}
