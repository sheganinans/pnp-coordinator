"""Review exact upstream policy versions; observations never authorize desk actions."""
import argparse
import difflib
import fcntl
from hashlib import sha256
import json
import os
import re
import sqlite3
import subprocess
import time

import frontier
import _upstream_controls as upstream

_SITE = 'https://pequalnp.com'
_JOIN = _SITE + '/join.txt'
_DESK = _SITE + '/desk'
_ASSET = re.compile(rb'\bsrc=[\'"]/?(assets/[0-9a-f]{8,64}/js/desk\.js)[\'"]')
_GIT_FILES = ('tools/pnp.sh', 'CONTRIBUTING.md', 'tools/check-lean.mjs')
_GIT_DIRS = ('.github/workflows', '.github/scripts', 'tools/bin')
_VERIFIER_SOURCE = 'verifier:compatibility'
_MAX = 512 * 1024
_INTERVAL = 300
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS policy_version (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, origin TEXT NOT NULL,
    observed INTEGER NOT NULL, digest TEXT, body BLOB, previous INTEGER,
    categories TEXT NOT NULL, review TEXT, reason TEXT, reviewed INTEGER);
CREATE INDEX IF NOT EXISTS policy_source ON policy_version(source,id DESC);
CREATE TABLE IF NOT EXISTS policy_scan (
    source TEXT PRIMARY KEY, observed INTEGER NOT NULL, state TEXT NOT NULL, origin TEXT);
'''
_CATEGORIES = {
    'admission/leases': r'lease|desk|\b(next|beat|release|hold|held|capacity|cooldown|throttl\w*|stop)\b',
    'proof/checker': r'check\w*|lean|\b(proof|kernel|axiom|format|import|refut\w*|cut|reduction)\b',
    'publication/credit': r'submit\w*|\b(points?|credit|pr|push|pull request|merg\w*|award\w*)\b',
}
_DISPOSITIONS = ('baseline', 'no-action', 'adopted', 'escalated')


def _site_bytes(url):
    body = subprocess.check_output(
        ['curl', '-q', '--proto', '=https', '--silent', '--fail', '--compressed', '--noproxy', '*',
         '--max-time', '15', '--max-filesize', str(_MAX), '--write-out', '\n%{response_code}', url],
        stderr=subprocess.DEVNULL, timeout=16, env={'PATH': os.environ.get('PATH', '')})
    raw, _, status = body.rpartition(b'\n')
    if status != b'200' or not raw or len(raw) > _MAX:
        raise ValueError('invalid policy source response')
    return raw


def _website_desk():
    match = _ASSET.search(_site_bytes(_DESK))
    if not match:
        raise ValueError('desk frontend asset was not observed')
    url = _SITE + '/' + match[1].decode('ascii')
    return url, _site_bytes(url)


def _validate_body(body):
    if len(body) > _MAX or not body or b'\0' in body:
        raise ValueError('policy source is empty, oversized or binary')
    return body.decode('utf-8')


def _git_snapshot(root):
    work = root.parent
    base = upstream._base(work)
    accepted = upstream.accepted(work)
    if base is None or accepted is None:
        raise ValueError('missing trusted policy pin')
    pin = accepted.sha
    tree = upstream._git(base, 'ls-tree', '-r', '-z', pin, '--', *_GIT_FILES, *_GIT_DIRS)
    files = {}
    for entry in tree.split(b'\0'):
        if not entry:
            continue
        fields, filename = entry.split(b'\t', 1)
        mode, kind, blob = fields.split()
        path = filename.decode('ascii')
        if path not in _GIT_FILES and not path.endswith(('.py', '.sh', '.js', '.mjs', '.ts', '.yml', '.yaml')):
            continue
        if mode not in (b'100644', b'100755') or kind != b'blob' or len(files) >= 64:
            raise ValueError('unexpected entry in trusted policy paths')
        raw = upstream._git(base, 'cat-file', 'blob', blob.decode('ascii'))
        _validate_body(raw)
        files['git:' + path] = (f'{pin}:{path}', raw)
    return pin, files


def _verifier_drift(root, accepted):
    script = root.parent.parent / 'proof.sh'
    try:
        raw = subprocess.check_output(
            ['bash', script, 'verifier-drift', accepted], stderr=subprocess.DEVNULL, timeout=8,
            env={'PATH': os.environ.get('PATH', ''), 'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1',
                 'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.SubprocessError):
        return None
    pin, _, paths = raw.partition(b'\0')
    if re.fullmatch(rb'[a-f0-9]{40}', pin) and raw.endswith(b'\0'):
        return pin.decode('ascii'), paths[:-1].split(b'\0') if paths else []
    return None


def _classify(source, old, new):
    if source == 'website:desk-ui':
        return ['website-advisory']
    if source == _VERIFIER_SOURCE:
        return ['proof/checker']
    if old is None or new is None:
        if source in ('website:join', 'git:tools/pnp.sh', 'git:CONTRIBUTING.md'):
            return list(_CATEGORIES)
        return ['proof/checker', 'publication/credit'] if '/workflows/' in source else ['proof/checker']
    lines = '\n'.join(line[1:] for line in difflib.unified_diff(
        old.decode().splitlines(), new.decode().splitlines(), n=0) if line.startswith(('+', '-')) and not line.startswith(('+++', '---')))
    matches = [category for category, pattern in _CATEGORIES.items() if re.search(pattern, lines, re.I)]
    # An unexplained change to an authority is not classified as cosmetic.
    return matches or ['needs-review']


def _observe(db, source, origin, body, now, *, baseline, repeat=False):
    row = db.execute('SELECT id,digest,body FROM policy_version WHERE source=? ORDER BY id DESC LIMIT 1', (source,)).fetchone()
    digest = sha256(body).hexdigest() if body is not None else None
    if not repeat and ((row is None and body is None) or (row is not None and row['digest'] == digest)):
        return None
    categories = _classify(source, row['body'] if row else None, body)
    event = 'removed' if body is None else ('baseline' if baseline else 'added') if row is None else 'changed'
    db.execute('INSERT INTO policy_version(source,origin,observed,digest,body,previous,categories) VALUES (?,?,?,?,?,?,?)',
               (source, origin, now, digest, body, row['id'] if row else None, json.dumps(categories)))
    return {'id': db.execute('SELECT last_insert_rowid()').fetchone()[0], 'source': source,
            'origin': origin, 'change': event, 'categories': categories}


def _scan_record(db, name, now, state, origin=None):
    db.execute('INSERT INTO policy_scan VALUES (?,?,?,?) ON CONFLICT(source) DO UPDATE SET '
               'observed=excluded.observed,state=excluded.state,origin=coalesce(excluded.origin,policy_scan.origin)',
               (name, now, state, origin))


def _observe_verifier(db, accepted, observation, now):
    warmed, paths = observation
    previous = db.execute('SELECT state,origin FROM policy_scan WHERE source=?', (_VERIFIER_SOURCE,)).fetchone()
    state = 'incompatible' if paths else 'compatible'
    _scan_record(db, _VERIFIER_SOURCE, now, state, warmed)
    if not paths or (previous is not None and tuple(previous) == (state, warmed)):
        return None
    body = (f'Warmed verifier {warmed}\nAccepted pin {accepted}\n'
            f'Changed compatibility paths ({len(paths)} total, up to 8 shown):\n' +
            ''.join(json.dumps(os.fsdecode(path[:240])) + '\n' for path in paths[:8])).encode()
    return _observe(db, _VERIFIER_SOURCE, f'{accepted}:verifier:{warmed}', body, now, baseline=False, repeat=True)


def scan(root, *, clock=time.time):
    updates = []
    for name, fetch in (('website:join', lambda: (_JOIN, _site_bytes(_JOIN))), ('website:desk-ui', _website_desk),
                        ('git', lambda: _git_snapshot(root))):
        now = int(clock())
        try:
            origin, body = fetch()
            if isinstance(body, bytes):
                _validate_body(body)
                if name == 'website:join' and b'JOIN THE ATTACK' not in body:
                    raise ValueError('unexpected join page')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            with frontier.journal(root, write=True) as db:
                db.executescript(_SCHEMA)
                _scan_record(db, name, now, 'unavailable')
            continue
        drift = _verifier_drift(root, origin) if name == 'git' else None
        with frontier.journal(root, write=True) as db:
            db.executescript(_SCHEMA)
            baseline = not db.execute("SELECT 1 FROM policy_scan WHERE source=? AND origin IS NOT NULL", (name,)).fetchone()
            _scan_record(db, name, now, 'current', origin)
            data: dict[str, tuple[str, bytes | None]] = dict(body) if isinstance(body, dict) else {name: (origin, body)}
            if name == 'git':
                for row in db.execute("SELECT DISTINCT source FROM policy_version WHERE source GLOB 'git:*'"):
                    data.setdefault(row['source'], (f"{origin}:{row['source'][4:]}", None))
            for key, (version, raw) in sorted(data.items()):
                if change := _observe(db, key, version, raw, now, baseline=baseline):
                    updates.append(change)
            if drift is not None and (change := _observe_verifier(db, origin, drift, now)):
                updates.append(change)
    return updates


def _read(root, command, args, clock):
    with frontier.journal(root, write=command == 'review') as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='policy_version'").fetchone():
            if command == 'review' or command == 'diff':
                raise ValueError('no policy observations')
            return {'sources': [], 'pending': 0, 'items': []}
        if command == 'review':
            if not args.reason.strip() or len(args.reason.encode()) > 512 or not args.reason.isprintable() or frontier.UUID.search(args.reason):
                raise ValueError('expected a short credential-free review reason')
            if db.execute('UPDATE policy_version SET review=?,reason=?,reviewed=? WHERE id=? AND review IS NULL',
                          (args.disposition, args.reason, int(clock()), args.id)).rowcount != 1:
                raise ValueError('unknown or already reviewed exact version')
            return {'id': args.id, 'review': args.disposition}
        if command == 'diff':
            row = db.execute('SELECT v.*,p.origin AS old_origin,p.body AS old_body FROM policy_version v '
                             'LEFT JOIN policy_version p ON p.id=v.previous WHERE v.id=?', (args.id,)).fetchone()
            if row is None:
                raise ValueError('unknown exact version')
            lines = difflib.unified_diff((row['old_body'] or b'').decode().splitlines(),
                                        (row['body'] or b'').decode().splitlines(),
                                        fromfile=row['old_origin'] or '/dev/null',
                                        tofile=row['origin'] if row['body'] is not None else '/dev/null', lineterm='')
            return '\n'.join(lines)
        select = 'SELECT id,source,origin,observed,digest,previous,categories,review,reason,reviewed FROM policy_version'
        if command == 'inbox' and not args.all:
            select += ' WHERE review IS NULL'
        rows = db.execute(select + ' ORDER BY id DESC LIMIT ?', (args.limit,)).fetchall()
        return {'sources': [dict(r) for r in db.execute('SELECT * FROM policy_scan ORDER BY source')],
                'pending': db.execute('SELECT count(*) FROM policy_version WHERE review IS NULL').fetchone()[0],
                'items': [{**dict(r), 'categories': json.loads(r['categories'])} for r in rows]}


def main(argv=None, *, root=frontier.DEFAULT, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('scan')
    sub.add_parser('watch')
    inbox = sub.add_parser('inbox')
    inbox.add_argument('--all', action='store_true', help='include explicitly reviewed versions')
    inbox.add_argument('--limit', type=int, choices=range(1, 65), default=16, metavar='1..64')
    sub.add_parser('diff').add_argument('id', type=int)
    review = sub.add_parser('review')
    review.add_argument('id', type=int)
    review.add_argument('disposition', choices=_DISPOSITIONS)
    review.add_argument('reason')
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command in ('watch', 'scan'):
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.open(root / 'policy-watch.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.command == 'watch':
                    print('upstream policy ready', flush=True)
                    while True:
                        changes = [c for c in scan(root, clock=clock)
                                   if c['change'] != 'baseline' and c['source'] != 'website:desk-ui']
                        if changes:
                            print('upstream policy review ' + frontier.encode(changes), flush=True)
                        time.sleep(_INTERVAL)
                result = scan(root, clock=clock)
        else:
            result = _read(root, args.command, args, clock)
        print(result if isinstance(result, str) else frontier.encode(result))
        return 0
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(2, f'upstream policy: {type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
