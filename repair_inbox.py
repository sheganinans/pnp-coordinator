"""Observe exact lifecycle-submitted GitHub rejections; retain pending Main handoffs locally."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

import lifecycle_publish as publish


WORK = publish.ROOT / '.workdir'
WEB = f'https://github.com/{publish.REPO}'
WORKFLOW = '.github/workflows/authoritative.yml'
WORKFLOW_ID = 427327653
# Accepted workflow versions reviewed for the same rejection record. A rename or
# a new workflow blob does not establish provenance.
REVIEWED_WORKFLOW_BLOBS = frozenset({
    'e9552e26f3fd7f42d30287a1e561b9be4f03805e',  # Original single check job.
    '6b7d9740fa39fdc6b3e615276e9e3432e49a1eb8',  # Conditional swap cleanup.
    '6ad31e5c712cd8ef393b306d781407f2064adca6',  # Intake-supplied reduction claims.
    '540cbb0477c989538c6bacce0ce2ef9c49c70b0c',  # Optional reader on acceptance.
})
CHECK_STEP = 'Run the BASE checker on the file (the only step that runs outside code)'
VERDICT_STEP = "Print the checker's last line, MANIFEST, and the verdict"
VERDICT_GROUP = '##[group]Run # SECOND WALL: the system\'s own tools only,'
TIMESTAMP = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z ')
SHA256 = re.compile(r'[0-9a-f]{64}')
SCAN_LIMIT = 40
SCAN_SECONDS = 30
INTERVAL = 90
STATE_SCHEMA = '''CREATE TABLE IF NOT EXISTS notice (
    pr INTEGER NOT NULL, revision INTEGER NOT NULL, head TEXT NOT NULL,
    checked_at TEXT NOT NULL, attempt INTEGER NOT NULL, evidence TEXT NOT NULL, handed_to TEXT,
    PRIMARY KEY (pr,revision,head)) WITHOUT ROWID'''


class ObservationError(RuntimeError):
    """The available evidence could not be checked without guessing."""


def get(route, *, log=False, missing=False):
    label = 'GitHub read'
    argv = [publish._tool('gh'), 'api', '--hostname', 'github.com', '--method', 'GET']
    if missing:
        argv.append('--include')
    code, output, _ = publish._exec([*argv, f'repos/{publish.REPO}/{route}'], label,
                                    publish._network_env(github=True), cwd=publish.ROOT,
                                    deadline=publish.GH_TIMEOUT, output_limit=4 * 1024 * 1024)
    if missing:
        headers, separator, body = output.partition(b'\r\n\r\n')
        if not separator:
            headers, separator, body = output.partition(b'\n\n')
        status = re.match(rb'HTTP/[0-9.]+ ([0-9]{3})\b', headers)
        if not separator or not status:
            raise ObservationError('unrecognized GitHub HTTP response')
        if code == 1 and status[1] == b'404' and publish._json(body, label).get('status') == '404':
            return None
        if status[1] != b'200':
            raise ObservationError('GitHub could not confirm the requested resource')
        output = body
    if code != 0:
        raise ObservationError('GitHub could not confirm the requested resource')
    return output.decode('utf-8', errors='replace') if log else publish._json(output, label)


def positive(value):
    return type(value) is int and value > 0


def exact_sha(value):
    return isinstance(value, str) and publish.SHA.fullmatch(value) is not None


def repository(data):
    return data.get('full_name') if isinstance(data, dict) else None


def trusted_run(run):
    return (positive(run.get('id')) and positive(run.get('run_attempt'))
            and run.get('workflow_id') == WORKFLOW_ID and run.get('path') == WORKFLOW
            and run.get('head_branch') == 'main' and exact_sha(run.get('head_sha'))
            and repository(run.get('repository')) == repository(run.get('head_repository')) == publish.REPO
            and (run.get('event'), run.get('status'), run.get('conclusion')) ==
            ('workflow_dispatch', 'completed', 'failure')
            and run.get('html_url') == f'{WEB}/actions/runs/{run["id"]}'
            and isinstance(run.get('run_started_at'), str)
            and TIMESTAMP.fullmatch(run['run_started_at'] + ' ') is not None)


def checker_job(run, api):
    response = api(f'actions/runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs?per_page=2')
    jobs = response['jobs']
    if response['total_count'] != len(jobs) or len(jobs) not in (1, 2):
        raise ObservationError('unexpected authoritative job list')
    check = reader = None
    for job in jobs:
        if not (positive(job.get('id'))
                and (job.get('run_id'), job.get('run_attempt'), job.get('head_sha')) ==
                (run['id'], run['run_attempt'], run['head_sha'])
                and job.get('status') == 'completed'
                and job.get('html_url') == f'{run["html_url"]}/job/{job["id"]}'):
            raise ObservationError('unexpected authoritative job identity')
        if job.get('name') == 'check' and job.get('conclusion') == 'failure' and check is None:
            check = job
        elif job.get('name') == 'read' and job.get('conclusion') == 'skipped' and reader is None:
            reader = job
        else:
            raise ObservationError('unexpected authoritative job disposition')
    if check is None or (reader is not None and reader['id'] == check['id']):
        raise ObservationError('missing or ambiguous authoritative check job')
    job = check
    steps = job['steps']
    check = [s for s in steps if s.get('name') == CHECK_STEP]
    verdict = [s for s in steps if s.get('name') == VERDICT_STEP]
    if len(check) != 1 or len(verdict) != 1:
        raise ObservationError('unexpected authoritative checker steps')
    if (check[0].get('status'), check[0].get('conclusion')) != ('completed', 'success'):
        return None  # Refusal before the checker or an interrupted checker; not a rejection.
    if ((verdict[0].get('status'), verdict[0].get('conclusion')) != ('completed', 'failure')
            or not positive(check[0].get('number')) or not positive(verdict[0].get('number'))
            or check[0]['number'] >= verdict[0]['number']):
        raise ObservationError('the authoritative verdict step did not complete as expected')
    return job, verdict[0]['number']


def rejection(log, base):
    """Parse only the reviewed terminal step's unquoted runner output, not echoed code/diagnostics."""
    lines = [TIMESTAMP.sub('', line.rstrip('\r'), count=1) for line in log.split('\n')
             if TIMESTAMP.match(line)]
    groups = [i for i, line in enumerate(lines) if line.startswith(VERDICT_GROUP)]
    if len(groups) != 1:
        raise ObservationError('missing or ambiguous authoritative verdict log group')
    start = groups[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith('##[group]')), len(lines))
    lines = lines[start:end]
    if lines.count('##[endgroup]') != 1:
        raise ObservationError('incomplete authoritative verdict log group')
    lines = lines[lines.index('##[endgroup]') + 1:]
    verdicts = [line for line in lines if line.startswith('VERDICT: ')]
    if len(verdicts) == 1 and verdicts[0].startswith(('VERDICT: FAULT (', 'VERDICT: REFUSED (')):
        return None
    if verdicts != ['VERDICT: REJECTED (checker exit 1)']:
        raise ObservationError('no complete verdict in the authoritative log group')
    records = [line.removeprefix('OUTSIDE ') for line in lines if line.startswith('OUTSIDE ')]
    marker = '----- what was checked -----'
    if len(records) != 1 or lines.count(marker) != 1:
        raise ObservationError('missing exact checker manifest or judged-file report')
    i = lines.index(marker)
    # Only our own ordinary submissions can enter the inbox; clear unrelated
    # runs without allocating/storing their diagnostic text or candidate bytes.
    judged = re.fullmatch(r'pull request: ([0-9]+)   gap: (\S+)   author \(credit\): (\S+)',
                          lines[i + 1] if i + 1 < len(lines) else '')
    if not judged or not (lines.index('OUTSIDE ' + records[0]) < i < lines.index(verdicts[0])):
        raise ObservationError('incomplete judged-file report')
    if judged[3].lower() != publish.OWNER:
        return None
    outside = json.loads(records[0])
    if not isinstance(outside, dict) or outside.keys() != {
            'pr', 'lemma', 'file', 'file_sha256', 'statement_sha256', 'kind'}:
        raise ObservationError('unexpected checker manifest')
    number, gap, path = (outside[k] for k in ('pr', 'lemma', 'file'))
    if outside['kind'] == 'reduce':
        return None
    if (not positive(number) or not isinstance(gap, str) or not publish.GAP.fullmatch(gap)
            or path != f"lean/PEqualNP/Outside/{gap.replace('-', '_')}.lean"
            or outside['kind'] not in ('check', 'refute')
            or not all(isinstance(outside[k], str) and SHA256.fullmatch(outside[k])
                       for k in ('file_sha256', 'statement_sha256'))):
        raise ObservationError('incomplete checker manifest')
    proof = re.fullmatch(r'head commit: ([0-9a-f]{40})   file: (\S+)   content hash: ([0-9a-f]{40})',
                         lines[i + 2] if i + 2 < len(lines) else '')
    if (not proof or proof[2] != path or (judged[1], judged[2]) != (str(number), gap)
            or lines[i + 3:i + 5] != [f'base commit: {base}   statement sha256: {outside["statement_sha256"]}',
                                     "Merge only while the pull request's head is still the head commit above."]
            or lines.index(verdicts[0]) < i + 5):
        raise ObservationError('checker report lacks exact head, blob, base or statement')
    return dict(outside, head=proof[1], blob=proof[3])


def journal(work):
    path = work / 'desk' / 'state.sqlite3'
    return closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True, timeout=5))


def submitted_since(work):
    if not (work / 'desk' / 'state.sqlite3').exists():
        return None
    with journal(work) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_job'").fetchone():
            return None
        first, = db.execute("""SELECT min(submitted_at) FROM lead_job
                               WHERE phase='submitted' AND reason='submitted'""").fetchone()
    return None if first is None else datetime.fromtimestamp(int(first), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def local_job(work, number):
    if not (work / 'desk' / 'state.sqlite3').exists():
        return None
    with journal(work) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_job'").fetchone():
            return None
        rows = db.execute('''SELECT j.lease,j.run,j.base,j.revision,j.source,j.source_sha,j.ready,j.commit_sha,
                                    l.gap,l.receipt FROM lead_job j JOIN lease l ON l.id=j.lease
                             WHERE j.pr=? AND j.phase='submitted' AND j.reason='submitted' LIMIT 2''',
                          (number,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise ObservationError('ambiguous lifecycle submission')
    job = dict(rows[0])
    run = Path(job['run'])
    if (run.parent != work / 'runs' or run.resolve() != run or not positive(job['revision'])
            or not exact_sha(job['commit_sha'])):
        raise ObservationError('invalid lifecycle submission identity')
    job['ready'] = json.loads(job['ready'])
    publish._ready(job, job['ready'])
    return job


def exact_open_pr(api, number, job):
    def identity(pr):
        try:
            return (pr['state'] == 'open' and pr['merged'] is False and type(pr['changed_files']) is int
                    and pr['changed_files'] == 1 and publish._pr_identity(pr, job, job['commit_sha']) == number)
        except publish.PublishError:
            return False

    if not identity(api(f'pulls/{number}')):
        return False
    ready = job['ready']
    files = api(f'pulls/{number}/files?per_page=2')
    if not (isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict)
            and (files[0].get('filename'), files[0].get('status'), files[0].get('sha')) ==
            (ready['path'], 'added', ready['git_blob'])):
        return False
    ref = api('git/ref/heads/main')
    accepted = ref['object']
    if ref['ref'] != 'refs/heads/main' or accepted['type'] != 'commit' or not exact_sha(accepted['sha']):
        raise ObservationError('could not confirm the current accepted pin')
    if api(f'contents/{ready["path"]}?ref={accepted["sha"]}', missing=True) is not None:
        return False
    # File lists and PR identity come from separate API reads; don't route a head
    # that changed while checking the one-file diff or accepted-path settlement.
    return identity(api(f'pulls/{number}'))


def inbox_path(work):
    return work / 'repair-inbox' / 'state.sqlite3'


def open_inbox(work):
    path = inbox_path(work)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ObservationError('unsafe repair inbox directory')
    os.close(os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600))
    return closing(sqlite3.connect(path, timeout=5))


def notice_key(item):
    return item['pr'], item['revision'], item['head']


def retain(work, item):
    with open_inbox(work) as db, db:
        db.execute(STATE_SCHEMA)
        # A late observation of an older run must not replace newer evidence.
        # An actual handoff deduplicates this revision/head even if re-judged.
        db.execute('''INSERT INTO notice VALUES(?,?,?,?,?,?,NULL)
                      ON CONFLICT(pr,revision,head) DO UPDATE SET checked_at=excluded.checked_at,
                          attempt=excluded.attempt,evidence=excluded.evidence
                      WHERE notice.handed_to IS NULL AND
                            (excluded.checked_at,excluded.attempt)>(notice.checked_at,notice.attempt)''',
                   (*notice_key(item), item['checker_started'], item['checker_attempt'], json.dumps(item)))


def ack(work, number, revision, head, lead):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', lead):
        raise ObservationError('expected the actual original lead job ID')
    if not inbox_path(work).exists():
        raise ObservationError('no such pending repair notice')
    with open_inbox(work) as db, db:
        updated = db.execute('''UPDATE notice SET handed_to=? WHERE pr=? AND revision=? AND head=?
                                AND (handed_to IS NULL OR handed_to=?)''',
                             (lead, number, revision, head, lead))
        if updated.rowcount != 1:
            raise ObservationError('no matching notice for this exact handoff')


def probe(run, api):
    if not trusted_run(run):
        return None
    checked = checker_job(run, api)
    if checked is None:
        return None
    job, step = checked
    evidence = rejection(api(f'actions/jobs/{job["id"]}/logs', log=True), run['head_sha'])
    return None if evidence is None else dict(evidence, job_url=f'{job["html_url"]}#step:{step}:1')


def observe(work, run, evidence, api):
    number = evidence['pr']
    job = local_job(work, number)
    if job is None:
        return
    ready = job['ready']
    if (evidence['head'], evidence['blob'], evidence['lemma'], evidence['file'], evidence['kind'],
            evidence['file_sha256'], evidence['statement_sha256']) != (
            job['commit_sha'], ready['git_blob'], job['gap'], ready['path'], ready['mode'],
            job['source_sha'], ready['statement_sha256']):
        return
    base = run['head_sha']
    source = api(f'contents/{WORKFLOW}?ref={base}')
    if (source.get('type'), source.get('path')) != ('file', WORKFLOW) or (
            source.get('sha') not in REVIEWED_WORKFLOW_BLOBS):
        raise ObservationError('authoritative workflow source needs review')
    if not exact_open_pr(api, number, job):
        return
    run_path = Path(job['run'])
    retain(work, dict(pr=number, pr_url=f'{WEB}/pull/{number}', verdict='REJECTED', head=job['commit_sha'],
                      gap=job['gap'], revision=job['revision'], run=str(run_path.relative_to(work.parent)),
                      lead_note=str((run_path / 'work.md').relative_to(work.parent)),
                      candidate_path=ready['path'], blob=ready['git_blob'], candidate_sha256=job['source_sha'],
                      candidate_url=f'https://github.com/{publish.FORK}/blob/{job["commit_sha"]}/{ready["path"]}',
                      checker_run=run['id'], checker_attempt=run['run_attempt'], checker_base=base,
                      checker_started=run['run_started_at'],
                      workflow=f'{WEB}/blob/{base}/{WORKFLOW}', log=evidence['job_url']))


# Never include a remote body, private database row, or subprocess stderr in diagnostics.
FAILED_READ = (ObservationError, publish.PublishError, OSError, sqlite3.Error, ValueError, KeyError, TypeError,
               AttributeError)


def pending(work, api=get):
    notices = []
    withheld = []
    if not inbox_path(work).exists():
        return notices, withheld
    with open_inbox(work) as db:
        retained = db.execute('SELECT evidence FROM notice WHERE handed_to IS NULL ORDER BY pr,revision,head').fetchall()
    for (raw,) in retained:
        item = json.loads(raw)
        number = item['pr']
        try:
            job = local_job(work, number)
            if (job is None or (job['revision'], job['commit_sha'], job['ready']['git_blob']) !=
                    (item['revision'], item['head'], item['blob']) or not exact_open_pr(api, number, job)):
                withheld.append({'pr': number, 'reason': 'submission-no-longer-current'})
                continue
            run = api(f'actions/runs/{item["checker_run"]}')
            if (not trusted_run(run) or (run['id'], run['run_attempt'], run['head_sha']) !=
                    (item['checker_run'], item['checker_attempt'], item['checker_base'])):
                withheld.append({'pr': number, 'reason': 'checker-attempt-no-longer-current'})
                continue
        except FAILED_READ:
            withheld.append({'pr': number, 'reason': 'could-not-revalidate'})
            continue
        notices.append(item)
    return notices, withheld


def comment_runs(api, number):
    rows = api(f'issues/{number}/comments?per_page=50')
    if not isinstance(rows, list):
        raise ObservationError('unavailable comment discovery')
    found = set()
    prefix = f'Run: {WEB}/actions/runs/'
    for row in rows:
        user = row.get('user') or {}
        if (user.get('login'), user.get('id'), user.get('type')) != ('pequalnp-intake[bot]', 360790873, 'Bot'):
            continue
        for line in row['body'].splitlines():
            match = re.fullmatch(re.escape(prefix) + r'([1-9][0-9]*)', line)
            if match:
                found.add(int(match[1]))
    return found, len(rows) >= 50


def scan(work, *, api=get, runs=(), prs=(), seen=None):
    # seen belongs to one watch process, not an acknowledgement or a durable claim
    # of coverage. Confirmed inbox rows outlive it. Only retain recent run keys.
    if seen is None:
        seen = {}
    checks, issues = [], []
    limited = False
    hints = {}
    deadline = None if runs or prs else time.monotonic() + SCAN_SECONDS
    if not runs and not prs:
        try:
            since = submitted_since(work)
            if since is not None:
                listed = api(f'actions/workflows/{WORKFLOW_ID}/runs?branch=main&event=workflow_dispatch'
                             f'&status=failure&per_page={SCAN_LIMIT}&created=%3E%3D{since}')
                rows, total = listed['workflow_runs'], listed['total_count']
                if not isinstance(rows, list) or type(total) is not int or total < len(rows):
                    raise ObservationError('malformed authoritative run listing')
                checks = rows[:SCAN_LIMIT]
                limited = total > len(checks)
        except FAILED_READ:
            issues.append('recent-actions-discovery-unavailable')
    else:
        hints = {run_id: None for run_id in runs}
        for number in prs:
            try:
                if local_job(work, number) is not None:
                    linked, bounded = comment_runs(api, number)
                    for run_id in linked:
                        targets = hints.setdefault(run_id, set())
                        if targets is not None:
                            targets.add(number)
                    limited |= bounded
            except FAILED_READ:
                issues.append(f'pr-{number}-comment-discovery-unavailable')
        for run_id in sorted(hints):
            try:
                run = api(f'actions/runs/{run_id}')
                if run.get('id') != run_id:
                    raise ObservationError('wrong run')
                checks.append(run)
            except FAILED_READ:
                issues.append(f'run-{run_id}-unavailable')
    fresh = {}
    considered = 0
    for run in checks:
        if deadline is not None and time.monotonic() >= deadline:
            limited = True
            issues.append('recent-actions-time-budget')
            break
        considered += 1
        if not isinstance(run, dict) or not positive(run.get('id')) or not positive(run.get('run_attempt')):
            issues.append('malformed-action-run')
            continue
        key = (run['id'], run['run_attempt'])
        try:
            evidence = seen[key] if key in seen and trusted_run(run) else probe(run, api)
            fresh[key] = evidence
            targets = hints.get(run['id'])
            if evidence is not None and (targets is None or evidence['pr'] in targets):
                observe(work, run, evidence, api)
        except FAILED_READ:
            issues.append(f'run-{run["id"]}-rejection-not-corroborated')
    seen.clear()
    seen.update(fresh)
    notices, withheld = pending(work, api)
    return dict(pending=notices, withheld=withheld, runs_considered=considered, bounded=limited, issues=issues)


def _cli_positive(text):
    if not re.fullmatch(r'[1-9][0-9]{0,17}', text):
        raise argparse.ArgumentTypeError('expected a positive numeric ID')
    return int(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='command', required=True)
    sweep = subs.add_parser('scan', help='bounded recent Actions discovery, or exact public evidence hints')
    sweep.add_argument('--run', type=_cli_positive, action='append', default=[], help='exact Actions run ID')
    sweep.add_argument('--pr', type=_cli_positive, action='append', default=[], help='follow scoped intake run links')
    subs.add_parser('pending', help='recover pending handoffs, requiring current GitHub evidence')
    subs.add_parser('watch', help='print repair pending wakeups for Main; never acknowledges delivery')
    done = subs.add_parser('ack', help='record an exact notice delivered to the original lead')
    done.add_argument('pr', type=_cli_positive)
    done.add_argument('--revision', type=_cli_positive, required=True)
    done.add_argument('--head', required=True, help='exact 40-hex SHA of the revision delivered')
    done.add_argument('--lead-handoff', required=True, metavar='LEAD', help='actual original lead job ID after delivery')
    args = parser.parse_args(argv)
    try:
        if args.command == 'ack':
            if not exact_sha(args.head):
                parser.error('ack requires the exact 40-hex head')
            ack(WORK, args.pr, args.revision, args.head, args.lead_handoff)
            print(f'acknowledged PR {args.pr} revision {args.revision}')
        elif args.command == 'pending':
            notices, withheld = pending(WORK)
            print(json.dumps(dict(pending=notices, withheld=withheld), indent=2))
        elif args.command == 'scan':
            print(json.dumps(scan(WORK, runs=args.run, prs=args.pr), indent=2))
        else:
            seen, emitted = {}, set()
            print('repair inbox ready', flush=True)
            while True:
                result = scan(WORK, seen=seen)
                for item in result['pending']:
                    key = notice_key(item)
                    if key not in emitted:
                        print('repair pending ' + json.dumps(item), flush=True)
                        emitted.add(key)
                if result['issues'] or result['withheld']:
                    print('repair inbox evidence incomplete; use scan or pending to inspect', file=sys.stderr,
                          flush=True)
                time.sleep(INTERVAL)
    except KeyboardInterrupt:
        return 0
    except ObservationError as exc:
        parser.exit(1, f'repair inbox: {exc}\n')
    except FAILED_READ:
        parser.exit(1, 'repair inbox: unavailable or inconsistent local/public evidence\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
