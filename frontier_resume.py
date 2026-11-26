"""Read durable frontier recovery state without contacting a source or a model."""
import hashlib
import json
from pathlib import Path
import re
import time

ATTEMPT = re.compile(r'[a-z0-9][a-z0-9-]{0,79}')
REVISION = re.compile(r'[0-9a-f]{64}')
LANES = {'accepted': 'accepted', 'accepted-live': 'accepted', 'advisory': 'advisory'}
ACCEPTED_CUTOFF = 'accepted_cutoff'
DISPOSITIONS = ('retained', 'applied', 'irrelevant')


def small_json(path, limit):
    if path.is_symlink() or not path.is_file():
        return None
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('oversized frontier recovery record')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('invalid frontier recovery record')
    return data, hashlib.sha256(raw).hexdigest()


def alert(root, attempt):
    if not ATTEMPT.fullmatch(attempt):
        raise ValueError('expected a canonical attempt ID')
    folder = root / 'attempts' / attempt
    if folder.is_symlink():
        raise ValueError('redirected frontier attempt')
    path = folder / 'parent-update.json'
    saved = small_json(path, 8192)
    if saved is None:
        raise ValueError('no saved significant alert for that attempt')
    data, revision = saved
    if data.get('attempt') != attempt or any(
        not isinstance(data.get(k), str) or not data[k].strip() or len(data[k]) > bound
        for k, bound in (('headline', 200), ('impact', 500))
    ):
        raise ValueError('invalid saved significant alert')
    return {'attempt': attempt, 'revision': revision, 'headline': data['headline'], 'impact': data['impact'],
            'file': str(path.relative_to(root))}


def resume(root, db, source, limit):
    saved = small_json(root / 'analysis-cursor.json', 2048)
    processed = saved[0] if saved else {}
    activity = {}
    for lane in LANES:
        marker = small_json(root / f'analysis-{lane}.json', 2048)
        if marker:
            activity[lane] = marker[0]
    available = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alert_review'").fetchone()
    unread = []
    for saved_path in sorted((root / 'attempts').glob('*/parent-update.json')):
        attempt = saved_path.parent.name
        try:
            item = alert(root, attempt)
        except (OSError, ValueError):
            # Point Main at a damaged record rather than silently dropping a push.
            item = {'attempt': attempt, 'state': 'invalid', 'file': str(saved_path.relative_to(root))}
        if available and 'revision' in item and db.execute(
            'SELECT 1 FROM alert_review WHERE attempt=? AND revision=?', (attempt, item['revision'])
        ).fetchone():
            continue
        unread.append(item)
        if len(unread) > limit:
            break
    return {
        'core': source['bootstrap'], 'catalog': source['catalog'],
        'sources': {name: source[name] for name in ('accepted', 'advisory', 'hub')},
        'proof_cards': source['proof_cards'],
        'analysis_cursors': {lane: processed.get(lane, None if lane == 'accepted-live' else 0)
                             for lane in LANES},
        'analysis_accepted_cutoff': processed.get(ACCEPTED_CUTOFF),
        'analysis_activity': activity, 'pending_observations': source['pending'],
        'unread_alerts': unread[:limit], 'more_alerts': len(unread) > limit,
    }


def review(root: Path, db, attempt, revision, disposition):
    if not REVISION.fullmatch(revision) or disposition not in DISPOSITIONS:
        raise ValueError('expected an exact alert revision and review disposition')
    if alert(root, attempt)['revision'] != revision:
        raise ValueError('alert changed; reopen the current saved alert before reviewing it')
    if not db.execute('INSERT OR IGNORE INTO alert_review VALUES(?,?,?,?)',
                      (attempt, revision, disposition, int(time.time()))).rowcount:
        raise ValueError('this exact alert was already reviewed')
