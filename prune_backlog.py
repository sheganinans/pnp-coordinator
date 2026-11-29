"""Private cohort and cursor state for historical pruning."""
from contextlib import closing
import sqlite3
import stat


STATE = 'run-prune.sqlite3'
RETRY_SECONDS = 3600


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
