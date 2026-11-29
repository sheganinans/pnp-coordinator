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


def observe(db, numbers, since):
    rows = sorted(replies(numbers), key=lambda row: (row[1]['createdAt'], row[1]['id']))
    out = []
    with db:
        for base, row in rows:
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

def watch(db, numbers, since):
    ready, failed = False, False
    while True:
        try:
            for seq, at, url in observe(db, numbers, since):
                print(f'priority discussion alert #{seq} {at}: {url}', flush=True)
            if not ready or failed:
                print(f'priority discussion ready; watching {", ".join(map(str, numbers))} every 30s', flush=True)
            ready, failed = True, False
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
            if not failed:
                print(f'priority discussion fault: {type(exc).__name__}', flush=True)
            failed = True
        time.sleep(60 if failed else 30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('discussion', type=int, nargs='+')
    args = parser.parse_args()
    numbers = tuple(dict.fromkeys(args.discussion))
    if len(numbers) > 8 or min(numbers) <= 0:
        parser.error('select one to eight positive Discussion numbers')
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True)
    with STATE.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(open_state(STATE)) as db:
            with db:
                db.execute('INSERT INTO coverage SELECT ? WHERE NOT EXISTS (SELECT 1 FROM coverage)', (int(time.time()),))
                (start,) = db.execute('SELECT MAX(last_scan) FROM coverage').fetchone()
            watch(db, numbers, datetime.fromtimestamp(start, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))


if __name__ == '__main__':
    main()
