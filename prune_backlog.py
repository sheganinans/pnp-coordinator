"""Private state and pressure admission for historical pruning only."""
from contextlib import closing
import math
import sqlite3
import stat


STATE = 'run-prune.sqlite3'
CHUNK_SECONDS = 5
RETRY_SECONDS = 3600
PSI = {'io': 5.0, 'memory': 1.0}  # full avg10, percent of wall time stalled


def _pressure_clear(root):
    for resource, limit in PSI.items():
        try:
            with (root / resource).open() as stream:
                full = next(line.split() for line in stream if line.startswith('full '))
            avg10 = float(next(field[6:] for field in full[1:] if field.startswith('avg10=')))
            if not math.isfinite(avg10) or not 0 <= avg10 < limit:
                return False
        except (OSError, ValueError, StopIteration):
            return False
    return True


def _connect(work):
    path = work / STATE
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        # No symlink following or world-readable cursor publication.
        path.touch(mode=0o600, exist_ok=False)
    else:
        if not stat.S_ISREG(mode):
            raise ValueError('expected a regular prune state database')
    return sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.05)


def _boundary(work, leased_cutoff):
    """Freeze existing terminal Recovery IDs and the leased release-time boundary once."""
    with closing(_connect(work)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS backlog (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), leased_cutoff REAL NOT NULL,
            recovery_after TEXT, lease_after REAL NOT NULL DEFAULT 0,
            run_after TEXT NOT NULL DEFAULT '', retry_at REAL NOT NULL DEFAULT 0)''')
        row = db.execute('SELECT leased_cutoff FROM backlog').fetchone()
        if row is not None:
            return row[0]
        db.execute('BEGIN')
        db.execute('CREATE TABLE IF NOT EXISTS recovery(id TEXT PRIMARY KEY) WITHOUT ROWID')
        research = work / 'proof-recovery/research.sqlite3'
        if research.exists():
            if research.resolve(strict=True) != research or not research.is_file():
                raise ValueError('expected a direct Recovery journal')
            db.execute('ATTACH DATABASE ? AS research_db', (research.as_uri() + '?mode=ro',))
            db.execute('''INSERT INTO recovery SELECT id FROM research_db.research
                         WHERE phase IN ('finding','skipped') AND result IS NOT NULL''')
        db.execute("INSERT INTO backlog(singleton,leased_cutoff,recovery_after) VALUES(1,?,'')", (leased_cutoff,))
        return leased_cutoff
