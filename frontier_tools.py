"""Load in Main's Python eval with `%load frontier_tools.py`; mount by exact name."""
from pathlib import Path
import sqlite3

import frontier as _frontier


@tool  # type: ignore[name-defined]  # omp's Python eval prelude registers this capability.
def frontier_lookup(view: str, key: str, cursor: str = '', pin: str = '') -> dict:
    """Page through local frontier evidence. Views: core/notes (topic), catalog (term), history (gap/PR), commits (gap/path). No network or writes."""
    if view not in ('core', 'notes', 'catalog', 'history', 'commits'):
        return {'error': 'unknown frontier view'}
    try:
        for limit in (8, 4, 2, 1):
            page = _frontier.lookup(Path(_frontier.DEFAULT), view, key, cursor, pin, limit)
            if len(_frontier.encode(page).encode()) <= 16384:
                return page
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return {'error': 'invalid or unavailable local frontier evidence; check selector and source status with Main'}
    return {'error': 'one result exceeds the bounded lookup response; ask Main for a reviewed excerpt'}
