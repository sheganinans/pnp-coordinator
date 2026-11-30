#!/usr/bin/env python3
"""Enroll independently observed native confirmed PRs in the feedback journal."""
import argparse
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

import repair_inbox as inbox


PAGE = 16
LEASE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
CONFIRMED = """
SELECT a.id, p.lease, p.gap, p.pin, {candidate}, {digest}, p.binding,
       {head}, {blob}, p.pr_number, a.reply_body
FROM intake_publication AS p
JOIN intake_leases AS l ON p.lease=l.lease AND p.gap=l.gap
JOIN intake_attempts AS a ON a.id=l.take_attempt
{repair}
WHERE p.phase='confirmed' AND a.kind='take' AND a.reply_status=200 AND a.id>?
ORDER BY a.id LIMIT ?
"""
PUBLICATIONS = CONFIRMED.format(candidate='p.candidate_path', digest='p.digest',
                                head='p.commit_sha', blob='p.blob_sha', repair='')
PUBLICATIONS_WITH_REPAIRS = CONFIRMED.format(
    candidate='CASE WHEN r.id IS NULL THEN p.candidate_path ELSE r.frozen END',
    digest='CASE WHEN r.id IS NULL THEN p.digest ELSE r.digest END',
    head='CASE WHEN r.id IS NULL THEN p.commit_sha ELSE r.new_head END',
    blob='CASE WHEN r.id IS NULL THEN p.blob_sha ELSE r.new_blob END',
    repair="""LEFT JOIN intake_repairs AS r ON r.id=(
        SELECT id FROM intake_repairs WHERE pr=p.pr_number AND phase='confirmed'
        ORDER BY id DESC LIMIT 1
    )""",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS gleam_feedback_binding (
    pr INTEGER NOT NULL, fingerprint TEXT NOT NULL,
    PRIMARY KEY (pr,fingerprint)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gleam_feedback_cursor (
    id INTEGER PRIMARY KEY CHECK(id=1), attempt INTEGER NOT NULL);
"""


def _binding(row):
    _, lease, gap, pin, candidate, digest, binding, head, blob, pr, reply = row
    try:
        grant = json.loads(reply)
    except (ValueError, RecursionError) as exc:
        raise inbox.ObservationError('invalid native grant') from exc
    assignment, receipt = grant['gap'], grant['lease']
    path = f"lean/PEqualNP/Outside/{gap.replace('-', '_')}.lean"
    if not (LEASE.fullmatch(lease) and inbox.publish.GAP.fullmatch(gap)
            and all(inbox.exact_sha(sha) for sha in (pin, head, blob))
            and isinstance(candidate, str) and candidate.startswith('/')
            and all(inbox.SHA256.fullmatch(d) for d in (digest, binding))
            and inbox.positive(pr) and assignment['id'] == gap and assignment['file'] == path
            and receipt['id'] == lease and receipt['terms']['kind'] == 'prove'):
        raise inbox.ObservationError('inconsistent native confirmation')
    # Persist only a fingerprint, not the private take response or publication binding.
    return path, sha256(json.dumps(row, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def _observe_and_register(work, api, row, path):
    _, lease, gap, pin, _, _, _, head, blob, number, _ = row
    route = f'pulls/{number}'
    lease_line = f'Lease: {lease}'

    def exact(pr):
        body = pr['body']
        if not (type(pr['number']) is int and pr['number'] == number
                and pr['head']['sha'] == head and pr['head']['ref'] == f'{gap}-{pin[:16]}'
                and type(pr['changed_files']) is int and pr['changed_files'] == 1
                and isinstance(body, str)
                and (body == lease_line or body.startswith((lease_line + '\n', lease_line + '\r\n')))):
            raise inbox.ObservationError('PR does not match the native confirmation')
        if pr['state'] == 'closed':
            # Reject malformed disposition evidence before feedback_scan can
            # create a journal row for it.
            datetime.fromisoformat(inbox._feedback_time(pr['closed_at']))
        return pr

    exact(inbox._feedback_pr(api, number))
    files = api(f'{route}/files?per_page=2')
    if not (isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict)
            and (files[0].get('filename'), files[0].get('status'), files[0].get('sha')) == (path, 'added', blob)):
        raise inbox.ObservationError('PR does not contain the one confirmed added blob')

    # The identity read inside feedback_scan must confirm the same head as the
    # read preceding /files; its existing ownership checks still apply.
    observed = False

    def pinned_api(request, **kwargs):
        nonlocal observed
        payload = api(request, **kwargs)
        if request == route:
            exact(payload)
            observed = True
        return payload

    issues = inbox.feedback_scan(work, api=pinned_api, numbers=(number,))
    return observed and f'{number}:identity' not in issues, len(issues)


def scan(native_db, work, *, api=inbox.get):
    """Read one bounded native page, registering at most FEEDBACK_BATCH PRs."""
    native_db, work = native_db.resolve(strict=True), work.resolve(strict=True)
    journal = inbox.inbox_path(work)
    if (not native_db.is_file() or not work.is_dir()
            or (journal.exists() and journal.samefile(native_db))):
        raise inbox.ObservationError('invalid or overlapping native database and observer work')
    result = dict(considered=0, enrolled=0, unverified=0, feedback_issues=0, more=False)
    deadline = time.monotonic() + inbox.FEEDBACK_SECONDS
    with closing(sqlite3.connect(f'{native_db.as_uri()}?mode=ro', uri=True, timeout=5)) as native:
        # Keep schema detection and the page in one read snapshot during upgrades.
        native.execute('BEGIN')
        has_repairs = native.execute("""SELECT 1 FROM sqlite_schema
            WHERE type='table' AND name='intake_repairs'""").fetchone()
        confirmed = PUBLICATIONS_WITH_REPAIRS if has_repairs else PUBLICATIONS
        # Probe the exact native schema before creating anything in the observer journal.
        native.execute(confirmed, (0, 0)).close()
        with inbox.open_inbox(work) as db:
            db.executescript(inbox.FEEDBACK_SCHEMA + SCHEMA)
            cursor, = db.execute('SELECT attempt FROM gleam_feedback_cursor WHERE id=1').fetchone() or (0,)
            rows = native.execute(confirmed, (cursor, PAGE + 1)).fetchall()
    # Do not hold a native SQLite snapshot or a journal write lock over GitHub reads.
    probes = 0
    with inbox.open_inbox(work) as db:
        for row in rows[:PAGE]:
            if probes >= inbox.FEEDBACK_BATCH or time.monotonic() >= deadline:
                break
            number = row[9]
            try:
                path, fingerprint = _binding(row)
                already = db.execute('''SELECT 1 FROM gleam_feedback_binding AS b
                    JOIN feedback_pr AS p ON p.pr=b.pr WHERE b.pr=? AND b.fingerprint=?''',
                                     (number, fingerprint)).fetchone()
                if not already:
                    probes += 1
                    verified, issues = _observe_and_register(work, api, row, path)
                    result['feedback_issues'] += issues
                    if not verified or db.execute('SELECT 1 FROM feedback_pr WHERE pr=?', (number,)).fetchone() is None:
                        raise inbox.ObservationError('exact PR was not registered')
                    with db:
                        db.execute('INSERT OR IGNORE INTO gleam_feedback_binding VALUES (?,?)', (number, fingerprint))
                    result['enrolled'] += 1
            except inbox.FAILED_READ:
                result['unverified'] += 1
            result['considered'] += 1
            cursor = row[0]
        result['more'] = result['considered'] < len(rows)
        # Wrap to reconsider withheld rows and confirmations behind the cursor.
        with db:
            db.execute('INSERT OR REPLACE INTO gleam_feedback_cursor VALUES (1,?)',
                       (cursor if result['more'] else 0,))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('scan', 'watch'))
    parser.add_argument('--native-db', required=True, type=Path, help='explicit native intake SQLite database')
    parser.add_argument('--work', required=True, type=Path, help='existing coordinator WORK for the feedback journal')
    args = parser.parse_args(argv)
    try:
        if args.command == 'scan':
            result = scan(args.native_db, args.work)
            print(json.dumps(result))
            return int(bool(result['unverified'] or result['feedback_issues']))
        print('native feedback discovery ready', flush=True)
        previous = None
        while True:
            result = scan(args.native_db, args.work)
            issues = (result['unverified'], result['feedback_issues'])
            if result['enrolled'] or (any(issues) and issues != previous):
                print('native feedback discovery ' + json.dumps(result), flush=True)
            previous = issues
            time.sleep(inbox.INTERVAL)
    except KeyboardInterrupt:
        return 0
    except inbox.FAILED_READ:
        print('native feedback discovery: unavailable or inconsistent native/observer state', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
