"""Observe GitHub feedback and exact checker rejections on submitted proof PRs."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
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
# This reviewed workflow also runs a non-authoritative pnp-gcp shadow. Only
# its standard GitHub-hosted checker path is reviewed for rejection evidence.
STANDARD_HOSTED_WORKFLOW_BLOB = '55be704a4ff4116266e3013a9ddb1eeddb96f837'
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
FEEDBACK_BATCH = 3
FEEDBACK_PAGE = 30
FEEDBACK_SECONDS = 20
FEEDBACK_CLOSED_GRACE = 7 * 86400
FEEDBACK_HINT_BOOTSTRAP = 1800
FEEDBACK_HINT_BATCH = 256
FEEDBACK_HINT_URL = re.compile(re.escape(WEB) + r'/pull/([1-9][0-9]{0,17})')
FEEDBACK_ROUTES = (
    ('comment', 'issues/{pr}/comments', 'issuecomment-'),
    ('review', 'pulls/{pr}/reviews', 'pullrequestreview-'),
    ('inline', 'pulls/{pr}/comments', 'discussion_r'),
)
FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback_pr (
    pr INTEGER PRIMARY KEY, polled INTEGER, closed INTEGER, lane INTEGER NOT NULL DEFAULT 0,
    comment_page INTEGER NOT NULL DEFAULT 1, review_page INTEGER NOT NULL DEFAULT 1,
    inline_page INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY, pr INTEGER NOT NULL, kind TEXT NOT NULL, remote INTEGER NOT NULL,
    revision TEXT NOT NULL, evidence TEXT NOT NULL, disposition TEXT, repair_job TEXT,
    UNIQUE(pr,kind,remote,revision));
CREATE INDEX IF NOT EXISTS feedback_unreviewed ON feedback(id) WHERE disposition IS NULL;
CREATE TRIGGER IF NOT EXISTS feedback_supersede AFTER INSERT ON feedback BEGIN
    UPDATE feedback SET disposition='superseded'
    WHERE pr=new.pr AND kind=new.kind AND remote=new.remote AND id<new.id AND disposition IS NULL;
END;
CREATE TABLE IF NOT EXISTS feedback_hint_cursor (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1), seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS feedback_hint (
    pr INTEGER PRIMARY KEY, seq INTEGER NOT NULL, attempted INTEGER, wrapped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS feedback_hint_source (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1), path TEXT NOT NULL);
"""
FEEDBACK_DECISIONS = ('no-action', 'settled', 'clarification', 'routed')


class ObservationError(RuntimeError):
    """The available evidence could not be checked without guessing."""


class WorkflowReviewRequired(ObservationError):
    def __init__(self, base, blob, reason='workflow-unreviewed'):
        super().__init__('authoritative workflow source or runner needs review')
        self.base, self.blob, self.reason = base, blob, reason


class ScanReadUnavailable(ObservationError):
    """A failed scan API operation identified only by a sanitized resource."""


def get(route, *, log=False, missing=False, deadline=None):
    label = 'GitHub read'
    argv = [publish._tool('gh'), 'api', '--hostname', 'github.com', '--method', 'GET']
    if missing:
        argv.append('--include')
    code, output, _ = publish._exec([*argv, f'repos/{publish.REPO}/{route}'], label,
                                    publish._network_env(github=True), cwd=publish.ROOT,
                                    deadline=publish.GH_TIMEOUT if deadline is None else deadline,
                                    output_limit=4 * 1024 * 1024)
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
    return closing(sqlite3.connect(f'{path.as_uri()}?mode=rw', uri=True, timeout=5))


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
    if evidence is None:
        return None
    standard_hosted = (job.get('labels') == ['ubuntu-24.04'] and type(job.get('runner_group_id')) is int
                       and job['runner_group_id'] == 0 and job.get('runner_group_name') == 'GitHub Actions')
    return dict(evidence, job_url=f'{job["html_url"]}#step:{step}:1', standard_hosted=standard_hosted)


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
    blob = source.get('sha')
    if (source.get('type'), source.get('path')) != ('file', WORKFLOW) or not exact_sha(blob):
        raise ObservationError('invalid authoritative workflow source identity')
    if blob == STANDARD_HOSTED_WORKFLOW_BLOB:
        if not evidence['standard_hosted']:
            raise WorkflowReviewRequired(base, blob, 'runner-unreviewed')
    elif blob not in REVIEWED_WORKFLOW_BLOBS:
        raise WorkflowReviewRequired(base, blob)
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
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notice'").fetchone():
            return notices, withheld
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

    def read(route, **options):
        try:
            return api(route, **options)
        except FAILED_READ:
            # Only public numeric Actions routes and fixed labels enter diagnostics.
            path = route.partition('?')[0]
            if re.fullmatch(r'actions/(?:runs/[0-9]+/attempts/[0-9]+/jobs|jobs/[0-9]+/logs)', path):
                resource = path
            else:
                resource = 'workflow-source' if path.startswith(f'contents/{WORKFLOW}') else 'upstream-state'
            raise ScanReadUnavailable(resource) from None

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
            evidence = seen[key] if key in seen and trusted_run(run) else probe(run, read)
            fresh[key] = evidence
            targets = hints.get(run['id'])
            if evidence is not None and (targets is None or evidence['pr'] in targets):
                observe(work, run, evidence, read)
        except WorkflowReviewRequired as exc:
            issues.append(f'run-{key[0]}-attempt-{key[1]}-{exc.reason}:{exc.base}:{exc.blob}')
        except ScanReadUnavailable as exc:
            issues.append(f'run-{key[0]}-attempt-{key[1]}-github-read-unavailable:{exc}')
        except FAILED_READ:
            issues.append(f'run-{key[0]}-rejection-not-corroborated')
    seen.clear()
    seen.update(fresh)
    notices, withheld = pending(work, api)
    return dict(pending=notices, withheld=withheld, runs_considered=considered, bounded=limited, issues=issues)


def _feedback_alert_state(work, configured):
    with open_inbox(work) as db, db:
        db.executescript(FEEDBACK_SCHEMA)
        saved = db.execute('SELECT path FROM feedback_hint_source WHERE singleton=1').fetchone()
        if not configured:
            return Path(saved[0]) if saved else None
        path = Path(configured).absolute()
        if saved is None or saved[0] != str(path):
            db.execute('''INSERT INTO feedback_hint_source VALUES (1,?)
                ON CONFLICT(singleton) DO UPDATE SET path=excluded.path''', (str(path),))
            # The first explicit launch may be upgrading an existing watcher.
            # Only a known change of source invalidates its sequence and hints.
            if saved is not None:
                db.execute('DELETE FROM feedback_hint_cursor')
                db.execute('DELETE FROM feedback_hint')
        return path


def _import_feedback_hints(db, path, now):
    saved = db.execute('SELECT seq FROM feedback_hint_cursor WHERE singleton=1').fetchone()
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as source:
        if saved is None:
            source.execute('BEGIN')
            cutoff = datetime.fromtimestamp(now - FEEDBACK_HINT_BOOTSTRAP, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            rows = source.execute('SELECT seq,url FROM event WHERE at>=? ORDER BY seq LIMIT ?',
                                  (cutoff, FEEDBACK_HINT_BATCH)).fetchall()
            last = rows[-1][0] if rows else source.execute('SELECT coalesce(max(seq),0) FROM event').fetchone()[0]
        else:
            rows = source.execute('SELECT seq,url FROM event WHERE seq>? ORDER BY seq LIMIT ?',
                                  (saved[0], FEEDBACK_HINT_BATCH)).fetchall()
            if not rows:
                return
            last = rows[-1][0]
    # The notification supplies a scheduling hint, not identity or authority.
    # Advance the feed cursor and coalesce already-enrolled PRs atomically.
    with db:
        db.executemany('''INSERT INTO feedback_hint(pr,seq)
            SELECT pr,? FROM feedback_pr WHERE pr=?
            ON CONFLICT(pr) DO UPDATE SET seq=excluded.seq,wrapped=0 WHERE excluded.seq>feedback_hint.seq''',
                       ((seq, int(match[1])) for seq, url in rows
                        if isinstance(url, str) and (match := FEEDBACK_HINT_URL.fullmatch(url))))
        db.execute('''INSERT INTO feedback_hint_cursor VALUES (1,?)
            ON CONFLICT(singleton) DO UPDATE SET seq=max(seq,excluded.seq)''', (last,))


def _submitted_prs(work):
    if not (work / 'desk' / 'state.sqlite3').exists():
        return []
    with journal(work) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_job'").fetchone():
            return []
        return db.execute("""SELECT pr FROM lead_job
                             WHERE phase='submitted' AND reason='submitted' AND pr>0""").fetchall()


def _feedback_targets(work, now, numbers, alert_state, issues):
    with open_inbox(work) as db:
        db.row_factory = sqlite3.Row
        db.executescript(FEEDBACK_SCHEMA)
        if numbers:
            return [dict(db.execute('SELECT * FROM feedback_pr WHERE pr=?', (number,)).fetchone()
                         or {'pr': number}) for number in numbers]
        # Close the ledger snapshot before the inbox commit can wait on its own readers.
        submitted = _submitted_prs(work)
        if submitted:
            with db:
                db.executemany('INSERT OR IGNORE INTO feedback_pr(pr) VALUES (?)', submitted)
        priority = []
        if alert_state is not None:
            try:
                _import_feedback_hints(db, alert_state, now)
            except FAILED_READ:
                issues.append('alert-journal-unavailable')
            priority = list(map(dict, db.execute('''SELECT p.*,h.seq AS hint_seq,h.wrapped
                FROM feedback_hint h JOIN feedback_pr p USING(pr)
                ORDER BY coalesce(h.attempted,0),h.seq LIMIT ?''', (FEEDBACK_BATCH - 1,))))
        excluded = [row['pr'] for row in priority]
        exclude_sql = 'AND p.pr NOT IN (' + ','.join('?' for _ in excluded) + ')' if excluded else ''
        history = list(map(dict, db.execute(f'''SELECT p.*,h.seq AS hint_seq,h.wrapped FROM feedback_pr p
            LEFT JOIN feedback_hint h USING(pr) WHERE (p.closed IS NULL OR p.closed>=?)
            {exclude_sql}
            ORDER BY coalesce(p.polled,0),p.pr DESC LIMIT ?''',
            (now - FEEDBACK_CLOSED_GRACE, *excluded, FEEDBACK_BATCH - len(priority)))))
        return priority[:1] + history + priority[1:]


def _feedback_pr(api, number):
    pr = api(f'pulls/{number}')
    head, base = pr['head'], pr['base']
    url = f'{WEB}/pull/{number}'
    if (pr['number'] != number or pr['html_url'] != url or pr['user']['login'].lower() != publish.OWNER
            or (repository(base['repo']), base['ref']) != (publish.REPO, 'main')
            or (repository(head['repo']) != publish.FORK
                and not (head['repo'] is None and pr['state'] == 'closed'
                         and head['user']['login'].lower() == publish.OWNER))
            or not exact_sha(head['sha']) or pr['state'] not in ('open', 'closed')
            or type(pr['merged']) is not bool or (pr['merged'] and pr['state'] != 'closed')):
        raise ObservationError('not an exact owned upstream PR')
    return pr


def _feedback_time(value):
    if not isinstance(value, str) or TIMESTAMP.fullmatch(value + ' ') is None:
        raise ObservationError('malformed GitHub feedback timestamp')
    return value


def _feedback_item(pr, kind, anchor, row):
    state = row['state'] if kind == 'review' else 'commented'
    if kind == 'review' and state == 'PENDING':
        return None
    remote = row['id']
    when = _feedback_time(row.get('updated_at') or row.get('submitted_at') or row.get('created_at'))
    head = row.get('commit_id')
    actor = row.get('user') or {}
    association = row.get('author_association')
    if (not positive(remote) or remote >= 2**63 or (head is not None and not exact_sha(head))
            or state not in ('commented', 'APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED')):
        raise ObservationError('malformed GitHub feedback')
    login = actor.get('login')
    if isinstance(login, str) and login.lower() == publish.OWNER:
        return None
    if not isinstance(login, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,39}(?:\[bot\])?', login):
        login = None
    if association not in ('OWNER', 'MEMBER', 'COLLABORATOR', 'CONTRIBUTOR', 'FIRST_TIME_CONTRIBUTOR',
                           'FIRST_TIMER', 'MANNEQUIN', 'NONE'):
        association = None
    evidence = dict(pr=pr['number'], pr_url=pr['html_url'], kind=kind, state=state,
                    url=f'{pr["html_url"]}#{anchor}{remote}', at=when, actor=login,
                    actor_id=actor['id'] if positive(actor.get('id')) else None, association=association,
                    event_head=head, observed_head=pr['head']['sha'])
    # Bodies are untrusted. Keep an edit fingerprint, not the body, in wakeups or the inbox.
    revision = sha256(json.dumps([when, state, head, row.get('body'), association]).encode()).hexdigest()
    return pr['number'], kind, remote, revision, json.dumps(evidence)


def feedback_scan(work, *, api=None, numbers=(), clock=time.time, alert_state=None):
    now = int(clock())
    stop = time.monotonic() + FEEDBACK_SECONDS
    issues = []
    targets = _feedback_targets(work, now, numbers, alert_state, issues)
    prioritize = any(target.get('hint_seq') is not None for target in targets)
    for index, target in enumerate(targets):
        start = time.monotonic()
        if start >= stop:
            issues.append('time-budget')
            break
        # A slow priority PR cannot use the historical slot's network budget.
        until = start + (stop - start) / (len(targets) - index) if prioritize else stop

        def read(route):
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise ObservationError('feedback read time budget exhausted')
            return get(route, deadline=min(publish.GH_TIMEOUT, remaining)) if api is None else api(route)

        number = target['pr']
        hint_seq = target.get('hint_seq')
        wrapped = target.get('wrapped') or 0
        complete = False
        pr = None
        closed = target.get('closed')
        lane = target.get('lane', 0)
        pages, events = {}, []
        try:
            pr = _feedback_pr(read, number)
            if pr['state'] == 'closed':
                closed = int(datetime.fromisoformat(_feedback_time(pr['closed_at'])).timestamp())
            else:
                closed = None
            if closed is None or closed >= now - FEEDBACK_CLOSED_GRACE:
                if closed is not None or target.get('closed') is not None:
                    state = 'merged' if pr['merged'] else pr['state']
                    at = _feedback_time(pr['closed_at'] or pr['updated_at'])
                    event = dict(pr=number, pr_url=pr['html_url'], url=pr['html_url'], kind='disposition',
                                 state=state, at=at, observed_head=pr['head']['sha'])
                    revision = state + ':' + at + ':' + pr['head']['sha']
                    events.append((number, 'disposition', number, revision, json.dumps(event)))
                for _ in FEEDBACK_ROUTES:
                    if time.monotonic() >= until:
                        issues.append(f'{number}:time-budget')
                        break
                    kind, route, anchor = FEEDBACK_ROUTES[lane]
                    bit = 1 << lane
                    lane = (lane + 1) % len(FEEDBACK_ROUTES)
                    if wrapped & bit:
                        continue
                    column = kind + '_page'
                    page = target.get(column, 1)
                    try:
                        rows = read(route.format(pr=number) + f'?per_page={FEEDBACK_PAGE}&page={page}')
                        if not isinstance(rows, list) or len(rows) > FEEDBACK_PAGE:
                            raise ObservationError('malformed GitHub feedback page')
                        events.extend(item for row in rows if (item := _feedback_item(pr, kind, anchor, row)))
                        pages[column] = page + 1 if len(rows) == FEEDBACK_PAGE else 1
                        if pages[column] == 1:
                            wrapped |= bit
                    except FAILED_READ:
                        issues.append(f'{number}:{kind}')
            complete = (closed is not None and closed < now - FEEDBACK_CLOSED_GRACE
                        or wrapped == (1 << len(FEEDBACK_ROUTES)) - 1)
        except FAILED_READ:
            issues.append(f'{number}:identity')
        with open_inbox(work) as db, db:
            if pr is not None:
                db.execute('INSERT OR IGNORE INTO feedback_pr(pr) VALUES (?)', (number,))
            db.execute('UPDATE feedback_pr SET polled=?,closed=?,lane=? WHERE pr=?', (now, closed, lane, number))
            for column, page in pages.items():
                db.execute(f'UPDATE feedback_pr SET {column}=? WHERE pr=?', (page, number))
            db.executemany('''INSERT OR IGNORE INTO feedback(pr,kind,remote,revision,evidence)
                              VALUES (?,?,?,?,?)''', events)
            if hint_seq is not None:
                if complete:
                    db.execute('DELETE FROM feedback_hint WHERE pr=? AND seq=?', (number, hint_seq))
                else:
                    db.execute('UPDATE feedback_hint SET attempted=?,wrapped=? WHERE pr=? AND seq=?',
                               (now, wrapped, number, hint_seq))
    return issues


def feedback_pending(work, number=None):
    with open_inbox(work) as db:
        db.executescript(FEEDBACK_SCHEMA)
        rows = db.execute('''SELECT id,revision,evidence FROM feedback WHERE disposition IS NULL
                             AND (? IS NULL OR pr=?) ORDER BY id LIMIT 50''', (number, number))
        return [dict(id=key, revision=revision, **json.loads(evidence)) for key, revision, evidence in rows]


def feedback_review(work, key, disposition, repair_job):
    if ((disposition == 'routed') != bool(repair_job) or
            repair_job is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', repair_job)):
        raise ObservationError('record the actual repair job ID only for routed feedback')
    with open_inbox(work) as db, db:
        db.executescript(FEEDBACK_SCHEMA)
        changed = db.execute('''UPDATE feedback SET disposition=?,repair_job=? WHERE id=?
                                AND disposition IS NULL''', (disposition, repair_job, key)).rowcount
        if not changed:
            raise ObservationError('no pending feedback with that ID')


def _feedback_wakeup(work, after):
    with open_inbox(work) as db:
        db.executescript(FEEDBACK_SCHEMA)
        count, last = db.execute('SELECT count(*),max(id) FROM feedback WHERE disposition IS NULL').fetchone()
    if last is not None and last > after:
        print(f'github feedback pending {json.dumps(dict(count=count, latest=last))}', flush=True)
        return last
    return after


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
    subs.add_parser('watch', help='print repair and GitHub feedback wakeups for Main')
    feedback = subs.add_parser('feedback-scan', help='scan bounded submission feedback; optionally track one exact owned PR')
    feedback.add_argument('--pr', type=_cli_positive)
    unread = subs.add_parser('feedback-pending', help='read unreviewed GitHub feedback (not a checker verdict)')
    unread.add_argument('--pr', type=_cli_positive)
    reviewed = subs.add_parser('feedback-review', help='record the disposition of one GitHub feedback alert')
    reviewed.add_argument('id', type=_cli_positive)
    reviewed.add_argument('disposition', choices=FEEDBACK_DECISIONS)
    reviewed.add_argument('--repair-job')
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
        elif args.command == 'feedback-scan':
            issues = feedback_scan(WORK, numbers=(args.pr,) if args.pr is not None else ())
            print(json.dumps(dict(pending=feedback_pending(WORK, args.pr), issues=issues)))
            return int(bool(issues))
        elif args.command == 'feedback-pending':
            print(json.dumps(feedback_pending(WORK, args.pr)))
        elif args.command == 'feedback-review':
            feedback_review(WORK, args.id, args.disposition, args.repair_job)
        else:
            seen, emitted = {}, set()
            latest, feedback_issues = 0, ()
            rejection_issues = ([], [])
            colocated_alerts = WORK / 'github-alerts' / 'inbox.sqlite3'
            external_alerts = _feedback_alert_state(WORK, os.environ.get('PNP_GITHUB_ALERT_STATE'))
            print('repair inbox ready', flush=True)
            latest = _feedback_wakeup(WORK, latest)
            while True:
                result = scan(WORK, seen=seen)
                for item in result['pending']:
                    key = notice_key(item)
                    if key not in emitted:
                        print('repair pending ' + json.dumps(item), flush=True)
                        emitted.add(key)
                current_rejection = (result['issues'], result['withheld'])
                if any(current_rejection) and current_rejection != rejection_issues:
                    detail = dict(issues=result['issues'], withheld=result['withheld'])
                    print('repair inbox evidence incomplete ' + json.dumps(detail), file=sys.stderr, flush=True)
                rejection_issues = current_rejection
                try:
                    alert_state = external_alerts or (colocated_alerts if colocated_alerts.is_file() else None)
                    current = tuple(feedback_scan(WORK, alert_state=alert_state))
                    latest = _feedback_wakeup(WORK, latest)
                except FAILED_READ:
                    current = ('inbox-unavailable',)
                if current and current != feedback_issues:
                    print('github feedback incomplete ' + json.dumps(current), file=sys.stderr, flush=True)
                feedback_issues = current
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
