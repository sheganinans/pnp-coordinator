#!/usr/bin/env python3
"""Private alerts for public proof methods, workflows, and measured performance."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time


HANDLES = {h.casefold(): h for h in (
    'grayboywilliams', 'odinfree', 'koolkao', 'foudress', 'NlkIas9', 'jdilley', 'Zigler', 'willakone',
)}
URL = re.compile(r'https://github\.com/open-goat/pequalnp-proofs/discussions/[1-9][0-9]*(?:#discussioncomment-[1-9][0-9]*)?')
LOGIN = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?')
WORKFLOW = re.compile(r'\b(?:Claude(?: Code)?|Copilot|Codex|Gemini|Colab|Grok Build|model routing|agent fleet|proof pipeline|throughput|worker per family|orchestrat\w*)\b', re.I)
PROOF = re.compile(r'\b(?:Lean|kernel|certificate|witness|refutation|exhaustive search|lower bound|upper bound|counterexample|proof method|checker)\b', re.I)
EVIDENCE = re.compile(r'\b(?:checked|proof|proved|benchmark|measured|replay|reproduce|generator|generate|algorithm|technique|method|template|script|split|witness|refutation|estimate|workflow|setup|works?)\b', re.I)
PERF_SUBJECT = re.compile(r'\b(?:Lean|kernel|checker|build|elaborat\w*|verif\w*|replay|model|inference|provider|proof|search|fleet)\b', re.I)
PERF_CONTEXT = re.compile(r'\b(?:benchmarks?|timings?|measured|wall(?: clock| time)?|latency|speedup|throughput|runtime|CPU|memory|peak|tokens per second|time limit|check time)\b', re.I)
PERF_UNITS = re.compile(r'\b\d+(?:\.\d+)?\s*(?:ms|secs?|seconds?|mins?|minutes?|hours?|s|GB|GiB|MB|MiB|tokens/s|proofs/hour|x|×)(?=\W|$)', re.I)
PERF_LOOKBACK = 1800
POLL = 120
OVERLAP = 180
FIELDS = 'url createdAt lastEditedAt author { login } bodyText'
QUERY = '''query { repository(owner:"open-goat",name:"pequalnp-proofs") {
  discussions(first:20,orderBy:{field:UPDATED_AT,direction:DESC}) { nodes {
    title updatedAt %s comments(last:6) { nodes { %s replies(last:3) { nodes { %s } } } }
  } }
} }''' % (FIELDS, FIELDS, FIELDS)
SCHEMA = '''
CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), floor INT NOT NULL, scanned INT NOT NULL);
CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY, at INT NOT NULL, author TEXT NOT NULL,
  topic TEXT NOT NULL, url TEXT NOT NULL UNIQUE);
'''


def stamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.utcoffset() is None:
        raise ValueError('missing time zone')
    return int(dt.timestamp())


def graph():
    p = subprocess.run(['gh', 'api', 'graphql', '--hostname', 'github.com', '-f', 'query='+QUERY],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)
    data = json.loads(p.stdout)
    if data.get('errors'):
        raise ValueError('partial GitHub response')
    return data['data']['repository']['discussions']['nodes']


def classify(row):
    login = (row.get('author') or {}).get('login') or ''
    url = row.get('url', '')
    if not LOGIN.fullmatch(login) or not URL.fullmatch(url):
        return None
    title = row.get('title') or ''
    text = title + '\n' + (row.get('bodyText') or '')
    if PERF_SUBJECT.search(text) and PERF_CONTEXT.search(text) and PERF_UNITS.search(text):
        return stamp(row.get('lastEditedAt') or row['createdAt']), login, 'performance', url
    handle = HANDLES.get(login.casefold())
    if not handle or not EVIDENCE.search(text):
        return None
    # A proof post can end with model attribution; that is not a workflow disclosure.
    if WORKFLOW.search(title):
        topic = 'workflow'
    elif PROOF.search(text):
        topic = 'proof-method'
    elif WORKFLOW.search(text):
        topic = 'workflow'
    else:
        return None
    return stamp(row.get('lastEditedAt') or row['createdAt']), handle, topic, url


def record(db, threads, now, initial_lookback):
    with db:
        db.execute('INSERT OR IGNORE INTO checkpoint VALUES(1,?,0)', (now-initial_lookback,))
        floor, scanned = db.execute('SELECT floor,scanned FROM checkpoint WHERE id=1').fetchone()
        cutoff = min(now, max(floor, scanned-OVERLAP))
        performance_since = now-PERF_LOOKBACK
        scan_since = min(cutoff, performance_since)
        items = []
        for thread in threads:
            if stamp(thread['updatedAt']) < scan_since:
                continue
            items.append(thread)
            for comment in thread['comments']['nodes']:
                items.append(comment)
                items.extend(comment['replies']['nodes'])
        matches = sorted(match for row in items if (match := classify(row))
                         and (performance_since if match[2] == 'performance' else cutoff) <= match[0] <= now)
        out = []
        for row in matches:
            recorded = db.execute('INSERT OR IGNORE INTO event(at,author,topic,url) VALUES(?,?,?,?) RETURNING id', row).fetchone()
            if recorded:
                out.append((recorded[0], *row))
        db.execute('UPDATE checkpoint SET scanned=max(scanned,?) WHERE id=1', (now,))
    return out, len(threads) == 20 and stamp(threads[-1]['updatedAt']) >= scan_since


def emit(row):
    seq, at, author, topic, url = row
    utc = datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    stream = 'performance' if topic == 'performance' else 'leader'
    print(f'{stream} alert #{seq} {utc} {author} {topic}: {url}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('watch', 'once', 'list'))
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--initial-lookback', type=int, default=600, metavar='SECONDS')
    args = parser.parse_args()
    if not 0 <= args.initial_lookback <= 900:
        parser.error('initial lookback must be between 0 and 900 seconds')
    if args.command == 'list':
        with closing(sqlite3.connect(args.state.resolve(strict=True).as_uri()+'?mode=ro', uri=True)) as db:
            for row in reversed(db.execute('SELECT id,at,author,topic,url FROM event ORDER BY id DESC LIMIT 20').fetchall()):
                emit(row)
        return
    os.umask(0o077)
    with closing(sqlite3.connect(args.state, timeout=2)) as db:
        db.executescript(SCHEMA)
        prior = None
        while True:
            try:
                now = int(time.time())
                rows, partial = record(db, graph(), now, args.initial_lookback)
                for row in rows:
                    emit(row)
                state = 'recent Discussion window may be partial' if partial else 'bounded Discussion scan ready'
                failed = False
            except (sqlite3.Error, OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError):
                state = 'Discussion scan unavailable; cursor unchanged'
                failed = True
            if state != prior:
                print('leader watcher: '+state, flush=True)
                prior = state
            if args.command == 'once':
                return int(failed)
            time.sleep(POLL)


if __name__ == '__main__':
    raise SystemExit(main())
