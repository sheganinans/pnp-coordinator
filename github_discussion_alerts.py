"""Notify Main of authorized upstream threads and replies in selected Discussions."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time

from github_alerts import open_state


REPO = 'open-goat/pequalnp-proofs'
ROOT = Path('.workdir/github-alerts')
STATE = ROOT / 'discussions.sqlite3'
PAGE = 'pageInfo { hasNextPage endCursor }'
ITEM = 'id url createdAt author { login }'
REPLIES = f'replies(first:30) {{ {PAGE} nodes {{ {ITEM} }} }}'
COMMENTS = f'{{ {PAGE} nodes {{ {ITEM} {REPLIES} }} }}'
DISCUSSION = f'id number url comments(first:30) {COMMENTS}'
_UPSTREAM_ROLES = frozenset({'OWNER', 'MEMBER', 'COLLABORATOR'})
_THREAD_OVERLAP_S = 120
_NEW_THREADS = (
    'query($cursor:String) { repository(owner:"open-goat",name:"pequalnp-proofs") { '
    'discussions(first:50, after:$cursor, orderBy:{field:CREATED_AT,direction:DESC}) { '
    f'{PAGE} nodes {{ number url createdAt author {{ login }} authorAssociation }}'
    ' } } }'
)


def query(text, **variables):
    command = ['gh', 'api', 'graphql', '-f', 'query='+text]
    for name, value in variables.items():
        command.extend(('-f', f'{name}={value}'))
    data = json.loads(subprocess.check_output(command, timeout=15, stderr=subprocess.DEVNULL))
    return data['data']


def pages(page, field, kind, identity, selection):
    while True:
        yield from page['nodes']
        info = page['pageInfo']
        if not info['hasNextPage']:
            return
        cursor = info['endCursor']
        if not cursor:
            raise ValueError('missing page cursor')
        text = (f'query($id:ID!,$cursor:String!) {{ node(id:$id) {{ ... on {kind} '
                f'{{ id {field}(first:30,after:$cursor) {selection} }} }} }}')
        node = query(text, id=identity, cursor=cursor)['node']
        if node['id'] != identity or node[field]['pageInfo']['endCursor'] == cursor:
            raise ValueError('invalid pagination')
        page = node[field]


def replies(numbers):
    selected = ' '.join(f'd{n}:discussion(number:{n}) {{ {DISCUSSION} }}' for n in numbers)
    response = query('query { repository(owner:"open-goat",name:"pequalnp-proofs") { '+selected+' } }')['repository']
    for n in numbers:
        node = response[f'd{n}']
        url = f'https://github.com/{REPO}/discussions/{n}'
        if node['number'] != n or node['url'] != url:
            raise ValueError('wrong Discussion')
        for comment in pages(node['comments'], 'comments', 'Discussion', node['id'], COMMENTS):
            yield url, comment
            yield from ((url, reply) for reply in pages(comment['replies'], 'replies', 'DiscussionComment',
                                                         comment['id'], f'{{ {PAGE} nodes {{ {ITEM} }} }}'))


def observe(db, subscriptions):
    cutoffs = {f'https://github.com/{REPO}/discussions/{n}': at for n, at in subscriptions.items()}
    return record_replies(db, ((base, cutoffs[base], row) for base, row in replies(subscriptions)))


def record_replies(db, updates):
    rows = sorted(updates, key=lambda item: (item[2]['createdAt'], item[2]['id']))
    out = []
    with db:
        for base, since, row in rows:
            author = ((row['author'] or {}).get('login') or '').lower()
            if author == 'sheganinans':
                continue
            at, url = row['createdAt'], row['url']
            if at < since:
                continue
            if not re.fullmatch(re.escape(base)+r'#discussioncomment-[1-9][0-9]*', url):
                raise ValueError('invalid comment URL')
            insert = db.execute('INSERT OR IGNORE INTO event(at,url,revision,signal) VALUES(?,?,?,?)',
                                (at, url, '', 'discussion reply'))
            if insert.rowcount:
                out.append((insert.lastrowid, at, url))
    return out


def utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _thread_checkpoint(db, now):
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS thread_checkpoint ('
                   'id INTEGER PRIMARY KEY CHECK(id=1), enrolled INTEGER NOT NULL, scanned INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO thread_checkpoint VALUES (1,?,?)', (now, now))
    return db.execute('SELECT enrolled,scanned FROM thread_checkpoint WHERE id=1').fetchone()


def _new_threads(cutoff):
    cursor = None
    seen = set()
    while True:
        data = query(_NEW_THREADS, **({'cursor': cursor} if cursor is not None else {}))
        page = data['repository']['discussions']
        for row in page['nodes']:
            at = row['createdAt']
            if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', at):
                raise ValueError('invalid Discussion creation time')
            if at < cutoff:
                return
            if row['authorAssociation'] not in _UPSTREAM_ROLES:
                continue
            author = (row['author'] or {}).get('login')
            if not author or author.lower() == 'sheganinans':
                continue
            n, url = row['number'], row['url']
            if (type(n) is not int or n <= 0 or url != f'https://github.com/{REPO}/discussions/{n}'
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?', author)):
                raise ValueError('invalid upstream Discussion identity')
            yield at, url, author
        info = page['pageInfo']
        if not info['hasNextPage']:
            return
        cursor = info['endCursor']
        if not cursor or cursor in seen:
            raise ValueError('invalid Discussion pagination')
        seen.add(cursor)


def observe_threads(db, now):
    enrolled, scanned = _thread_checkpoint(db, now)
    cutoff = datetime.fromtimestamp(max(enrolled, scanned - _THREAD_OVERLAP_S), timezone.utc)
    rows = sorted(_new_threads(cutoff.strftime('%Y-%m-%dT%H:%M:%SZ')))
    out = []
    with db:
        for at, url, author in rows:
            insert = db.execute('INSERT OR IGNORE INTO event(at,url,revision,signal) VALUES(?,?,?,?)',
                                (at, url, '', f'new upstream discussion by {author}'))
            if insert.rowcount:
                out.append((insert.lastrowid, at, url, author))
        db.execute('UPDATE thread_checkpoint SET scanned=max(scanned,?) WHERE id=1', (now,))
    return out


def registry(db):
    return dict(db.execute('SELECT number,since FROM subscription ORDER BY number'))


def comment_registry(db):
    return db.execute('SELECT url,node,since FROM comment_subscription ORDER BY url').fetchall()


def comment_base(url):
    match = re.fullmatch(r'(https://github\.com/'+re.escape(REPO)+r'/discussions/([1-9][0-9]*))'
                         r'#discussioncomment-[1-9][0-9]*', url)
    if not match or len(match[2]) > 10 or int(match[2]) > 2147483647:
        raise ValueError('expected an exact upstream Discussion comment permalink')
    return match[1], int(match[2])


def comment_anchor(url):
    base, number = comment_base(url)
    node = query('query { repository(owner:"open-goat",name:"pequalnp-proofs") { '
                 f'discussion(number:{number}) {{ {DISCUSSION} }} }} }}')['repository']['discussion']
    if node is not None and node['url'] == base and node['number'] == number:
        for comment in pages(node['comments'], 'comments', 'Discussion', node['id'], COMMENTS):
            if comment['url'] == url or any(
                reply['url'] == url for reply in pages(comment['replies'], 'replies', 'DiscussionComment',
                                                       comment['id'], f'{{ {PAGE} nodes {{ {ITEM} }} }}')
            ):
                return comment['id'], comment['url']
    raise ValueError('upstream Discussion comment not found')


def comment_replies(subscriptions):
    ids = json.dumps([node for _, node, _ in subscriptions])
    text = (f'query {{ nodes(ids:{ids}) {{ ... on DiscussionComment {{ id discussion {{ url }} '
            f'{REPLIES} }} }} }}')
    for (url, identity, since), node in zip(subscriptions, query(text)['nodes'], strict=True):
        if node is None:  # The anchor may have been deleted; retain enrollment history.
            continue
        base, _ = comment_base(url)
        if node['id'] != identity or node['discussion']['url'] != base:
            raise ValueError('wrong subscribed comment identity')
        for row in pages(node['replies'], 'replies', 'DiscussionComment', identity, f'{{ {PAGE} nodes {{ {ITEM} }} }}'):
            yield base, since, row


def watch(db):
    previous = None
    while True:
        subscribed = registry(db)
        numbers = tuple(subscribed)
        faults = []
        try:
            for seq, at, url, author in observe_threads(db, int(time.time())):
                print(f'priority discussion alert #{seq} {at} new upstream thread by {author}: {url}', flush=True)
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
            faults.append(('upstream thread discovery', type(exc).__name__))
        for start in range(0, len(numbers), 8):
            batch = numbers[start:start+8]
            try:
                for seq, at, url in observe(db, {n: subscribed[n] for n in batch}):
                    print(f'priority discussion alert #{seq} {at}: {url}', flush=True)
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
                faults.append((batch, type(exc).__name__))
        comments = comment_registry(db)
        for start in range(0, len(comments), 8):
            batch = comments[start:start+8]
            try:
                for seq, at, url in record_replies(db, comment_replies(batch)):
                    print(f'priority discussion alert #{seq} {at}: {url}', flush=True)
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
                faults.append(('comment subscriptions', type(exc).__name__))
        state = (numbers, comments, faults)
        if state != previous:
            if faults:
                for batch, error in faults:
                    print(f'priority discussion fault: {error} reading {batch}', flush=True)
            else:
                selected = ', '.join(map(str, numbers)) or 'no enrolled threads'
                print(f'priority discussion ready; discovering new upstream threads, watching {selected}, '
                      f'{len(comments)} comment anchors every 30s', flush=True)
            previous = state
        time.sleep(60 if faults else 30)


def register(db, numbers, since):
    # Validate each bounded batch before changing registry state.
    for start in range(0, len(numbers), 8):
        batch = numbers[start:start+8]
        fields = ' '.join(f'd{n}:discussion(number:{n}) {{ number url }}' for n in batch)
        repo = query('query { repository(owner:"open-goat",name:"pequalnp-proofs") { '+fields+' } }')['repository']
        for n in batch:
            if repo[f'd{n}'] != {'number': n, 'url': f'https://github.com/{REPO}/discussions/{n}'}:
                raise ValueError(f'upstream Discussion #{n} not found')
    with db:
        db.executemany('INSERT OR IGNORE INTO subscription VALUES (?,?)', ((n, since) for n in numbers))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=STATE)
    actions = parser.add_subparsers(dest='command', required=True)
    actions.add_parser('watch', help='run the single alert watcher')
    actions.add_parser('list', help='show enrolled Discussion links')
    for action in ('add', 'remove'):
        cmd = actions.add_parser(action)
        cmd.add_argument('discussion', type=int, nargs='+')
    for action in ('add-comment', 'remove-comment'):
        cmd = actions.add_parser(action)
        cmd.add_argument('url')
    args = parser.parse_args()
    numbers = tuple(dict.fromkeys(getattr(args, 'discussion', ())))
    if any(n <= 0 or n > 2147483647 for n in numbers):
        parser.error('expected a positive GitHub Discussion number')
    os.umask(0o077)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    with closing(open_state(args.state)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS subscription (number INTEGER PRIMARY KEY, since TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS comment_subscription (url TEXT PRIMARY KEY,node TEXT NOT NULL,since TEXT NOT NULL)')
        if args.command == 'watch':
            with args.state.with_suffix('.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                watch(db)
        elif args.command == 'add':
            try:
                register(db, numbers, utc_now())
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
                parser.exit(1, f'Could not enroll {numbers}: {type(exc).__name__}\n')
        elif args.command == 'remove':
            with db:
                db.executemany('DELETE FROM subscription WHERE number=?', ((n,) for n in numbers))
        elif args.command == 'add-comment':
            try:
                since = utc_now()
                node, anchor = comment_anchor(args.url)
                with db:
                    db.execute('INSERT OR IGNORE INTO comment_subscription VALUES (?,?,?)', (args.url,node,since))
                print(f'Following replies to {anchor}')
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
                parser.exit(1, f'Could not enroll comment: {type(exc).__name__}\n')
        elif args.command == 'remove-comment':
            with db:
                db.execute('DELETE FROM comment_subscription WHERE url=?', (args.url,))
        else:
            for n, at in registry(db).items():
                print(f'{at} https://github.com/{REPO}/discussions/{n}')
            for url, _, at in comment_registry(db):
                print(f'{at} {url}')


if __name__ == '__main__':
    main()
