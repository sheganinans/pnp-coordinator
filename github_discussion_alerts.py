"""Notify Main of individual comments and replies in selected upstream Discussions."""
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
    rows = sorted(replies(subscriptions), key=lambda row: (row[1]['createdAt'], row[1]['id']))
    out = []
    with db:
        for base, row in rows:
            author = ((row['author'] or {}).get('login') or '').lower()
            if author == 'sheganinans':
                continue
            at, url = row['createdAt'], row['url']
            if at < cutoffs[base]:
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


def registry(db):
    return dict(db.execute('SELECT number,since FROM subscription ORDER BY number'))


def watch(db):
    previous = None
    while True:
        subscribed = registry(db)
        numbers = tuple(subscribed)
        faults = []
        for start in range(0, len(numbers), 8):
            batch = numbers[start:start+8]
            try:
                for seq, at, url in observe(db, {n: subscribed[n] for n in batch}):
                    print(f'priority discussion alert #{seq} {at}: {url}', flush=True)
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
                faults.append((batch, type(exc).__name__))
        state = (numbers, faults)
        if state != previous:
            if faults:
                for batch, error in faults:
                    print(f'priority discussion fault: {error} reading {batch}', flush=True)
            else:
                selected = ', '.join(map(str, numbers)) or 'no enrolled threads'
                print(f'priority discussion ready; watching {selected} every 30s', flush=True)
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
    args = parser.parse_args()
    numbers = tuple(dict.fromkeys(getattr(args, 'discussion', ())))
    if any(n <= 0 or n > 2147483647 for n in numbers):
        parser.error('expected a positive GitHub Discussion number')
    os.umask(0o077)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    with closing(open_state(args.state)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS subscription (number INTEGER PRIMARY KEY, since TEXT NOT NULL)')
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
        else:
            for n, at in registry(db).items():
                print(f'{at} https://github.com/{REPO}/discussions/{n}')


if __name__ == '__main__':
    main()
