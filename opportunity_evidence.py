"""Exact public inputs for independent research, not proof or desk authority."""
from functools import partial
from hashlib import sha256
import json
import re
import time
from typing import Any
from unicodedata import category

import frontier_hub as hub
import frontier_sources as sources
import repair_inbox as inbox


class EvidenceUnavailable(RuntimeError):
    """The bounded public observation was incomplete or invalid; retain unknown."""


class _StatementUnavailable(EvidenceUnavailable):
    def __init__(self, code: str, **fetch: str | int):
        self.code = code
        self.fetch = fetch
        super().__init__('public statement could not be corroborated')


class EvidenceThrottled(EvidenceUnavailable):
    """GitHub constrained the public corroboration lane; this is not a verdict."""

    def __init__(self, retry_at):
        self.retry_at = retry_at
        super().__init__('public GitHub corroboration rate limited')


_GAP = re.compile(r'L-([a-z0-9]{1,12})-([0-9]{3,9})')
_STATUS = {'c': 'checked', 'j': 'conjecture', 'w': 'in_work', 'r': 'refuted',
           'b': 'blocked', 'x': 'retired'}  # Public site's data.js LETTER.
_MAP = re.compile(r'data/map/overview\.([0-9a-f]{12})\.json')
_REF = re.compile(r'[0-9a-f]{12}')
_PROGRAM_CAP = 4 * 1024 * 1024
_LEMMA_CAP = 256 * 1024
_STATEMENT_CAP = 8 * 1024
# A type, not a Lean file, a markdown prompt, or an instruction channel. The
# lexical screen is conservative; it does not elaborate these untrusted bytes.
_NOT_TYPE = re.compile(
    r'--|/-|-/|["`]|</?[A-Za-z][A-Za-z0-9_.:-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*=[^<>\n]{0,256})?[ \t]*/?>'
    r'|(?im:^\s*(?:import|theorem|lemma|axiom|namespace|def|set_option|#\w+)\s)'
    r'|(?i:\b(?:ignore|disregard|override)\s+(?:all\s+|the\s+)?(?:previous|prior|above|system)\b)'
)


def _read_site(get, ref, cap, deadline, stage, digest=None):
    try:
        raw = get(ref, cap, deadline)
    except hub._FetchFailed as exc:
        fields = {'http_status': exc.status} if exc.status is not None else {}
        raise _StatementUnavailable('statement-fetch', fetch_stage=stage, fetch_reason=exc.reason, **fields) from None
    except (hub._Invalid, OSError, ValueError, RecursionError):
        raise _StatementUnavailable('statement-fetch', fetch_stage=stage, fetch_reason='transport') from None
    if not isinstance(raw, bytes) or not raw or len(raw) > cap:
        raise hub._Invalid()
    if digest is not None and sha256(raw).hexdigest()[:12] != digest:
        raise hub._Invalid()
    return hub._document(raw, deadline)


def statement(gap: str, *, get=hub._fetch) -> dict | None:
    """Read the site's exact current versioned Lean statement for a canonical id.

    The optional transport takes (relative reference, byte cap, deadline) and
    returns bytes. A missing id returns None. Mode and imports for an open gap
    are not part of this public export; artifact dependencies aren't imports.
    """
    match = _GAP.fullmatch(gap) if isinstance(gap, str) else None
    if match is None:
        return None
    key, suffix = match.groups()
    n = int(suffix)
    if not n or suffix != f'{n:03d}':
        return None
    deadline = time.monotonic() + hub._BUDGET
    try:
        head = _read_site(get, hub._HEAD, hub._HEAD_BYTES, deadline, 'head')
        files = head.get('files')
        map_ref = files.get('map') if isinstance(files, dict) else None
        versioned = _MAP.fullmatch(map_ref) if isinstance(map_ref, str) and len(map_ref) <= 64 else None
        if (head.get('layout') != hub._LAYOUT or not hub._matches(head.get('version'), hub._VERSION, 16)
                or versioned is None or not isinstance(map_ref, str)):
            raise hub._Invalid()
        overview = _read_site(get, map_ref, 192 * 1024, deadline, 'overview', versioned[1])
        programs = hub._records(overview, 'programs', 128)
        if not all(isinstance(p, dict) for p in programs):
            raise hub._Invalid()
        matches = [p for p in programs if p.get('key') == key]
        if not matches:
            return None
        if len(matches) != 1:
            raise hub._Invalid()
        p = matches[0]
        program, status, program_ref = p.get('id'), p.get('status'), p.get('file')
        if not hub._matches(program, hub._PROGRAM, 64) or not isinstance(status, str):
            raise hub._Invalid()
        if n > len(status) or status[n - 1] == '-':
            return None
        letter = status[n - 1]
        prefix = f'data/map/program/{program}.'
        if (letter not in _STATUS or not isinstance(program_ref, str)
                or not program_ref.startswith(prefix) or not program_ref.endswith('.json')
                or not _REF.fullmatch(program_ref[len(prefix):-5])):
            raise hub._Invalid()
        export = _read_site(get, program_ref, _PROGRAM_CAP, deadline, 'program', program_ref[-17:-5])
        if (export.get('key'), export.get('program')) != (key, program):
            raise hub._Invalid()
        node = None
        for row in hub._records(export, 'nodes', 100_000):
            if not isinstance(row, list) or len(row) < 4 or type(row[0]) is not int or row[0] <= 0:
                raise hub._Invalid()
            if row[0] == n:
                if node is not None or row[1] != letter or not hub._matches(row[3], _REF, 12):
                    raise hub._Invalid()
                node = row
        if node is None:
            raise hub._Invalid()
        ref = f'data/lemma/{gap}.{node[3]}.json'
        item = _read_site(get, ref, _LEMMA_CAP, deadline, 'lemma', node[3])
        if (item.get('id'), item.get('program'), item.get('status')) != (gap, program, _STATUS[letter]):
            raise hub._Invalid()
        text = item.get('formal_statement')
        if (not isinstance(text, str) or not text.strip() or len(text) > _STATEMENT_CAP
                or _NOT_TYPE.search(text)
                or any(category(c).startswith('C') for c in text if c not in '\n\t')):
            raise hub._Invalid()
        encoded = text.encode('utf-8')
        digest = sha256(encoded).hexdigest()
        if len(encoded) > _STATEMENT_CAP or item.get('statement_hash') != f'sha256:{digest}':
            raise hub._Invalid()
        return dict(gap=gap, statement=text, statement_sha256=digest, source=hub._ORIGIN + ref)
    except (hub._Invalid, OSError, ValueError, RecursionError):
        raise _StatementUnavailable('statement-validation') from None


_COMMENT_LIMIT = 50
_PR_BUDGET = 35.0
_LOG_CAP = 4 * 1024 * 1024
_API_LIMIT = 2**63
_ORDINARY_PATH = re.compile(r'lean/PEqualNP/Outside/L_[a-z0-9]+(?:_[a-z0-9]+)*\.lean')
_INTAKE = ('pequalnp-intake[bot]', 360790873, 'Bot')
_FAULT_CODES = {'124': 'timeout', '3': 'fault', '137': 'fault'}
_FAULT_COMMENT = re.compile(
    r'Checked on the base repository at commit `[0-9a-f]{10}`\.\n\n'
    r'\*\*FAULT \(checker exit (124|3|137)\)\*\*\n\n'
    rf'Run: {re.escape(inbox.WEB)}/actions/runs/([1-9][0-9]{{0,18}})\n\n'
    r'This is an automatic message\. A new commit on this pull request is checked again\.\n?'
)
_REPORT = '----- what was checked -----'
_REPORT_END = "Merge only while the pull request's head is still the head commit above."


def _public_api(route, *, deadline, log=False) -> Any:
    if time.monotonic() >= deadline:
        raise inbox.ObservationError('public read budget elapsed')
    if log:
        # GitHub's documented job-log endpoint needs authentication even for
        # this public repository. Use the existing reviewed read-only connector.
        if deadline - time.monotonic() < inbox.publish.GH_TIMEOUT:
            raise inbox.ObservationError('public read budget elapsed')
        return inbox.get(route, log=True)
    return sources._pr_get('/' + route, deadline)


def _pr_identity(api, number):
    pr = api(f'pulls/{number}')
    target, head, state, count = sources._pr_pin(pr, number)
    if (pr['html_url'] != f'{inbox.WEB}/pull/{number}' or pr['base']['repo']['private'] is not False
            or target[:2] != (sources.REPO, 'main')):
        raise inbox.ObservationError('wrong public PR identity')
    return target, head, state, count


def _fault_hint(api, number):
    rows = api(f'issues/{number}/comments?per_page={_COMMENT_LIMIT}')
    if not isinstance(rows, list) or len(rows) >= _COMMENT_LIMIT:
        raise inbox.ObservationError('incomplete PR comment window')
    prior = 0
    newest = None
    for row in rows:
        comment_id = row['id']
        if not inbox.positive(comment_id) or not prior < comment_id < _API_LIMIT:
            raise inbox.ObservationError('malformed PR comment order')
        prior = comment_id
        user = row['user']
        if not isinstance(user, dict):
            raise inbox.ObservationError('missing PR comment author')
        if (user.get('login'), user.get('id'), user.get('type')) != _INTAKE:
            continue
        if row['issue_url'] != f'{sources.API_URL}/issues/{number}':
            raise inbox.ObservationError('wrong PR comment identity')
        body = row['body']
        if not isinstance(body, str):
            raise inbox.ObservationError('malformed intake comment')
        # A newer bot comment that says pending, accepted, or anything we
        # cannot interpret supersedes the old discovery hint.
        newest = (comment_id, body)
    if newest is None or len(newest[1]) > 1_024:
        return None
    match = _FAULT_COMMENT.fullmatch(newest[1])
    if not match or int(match[2]) >= _API_LIMIT:
        return None
    # The displayed base prefix is not an authoritative run SHA. Only the
    # job log at the full workflow pin can bind the exact checked identity.
    return newest[0], match[1], int(match[2])


def _checker_job(run, api):
    def jobs(route):
        response = api(route)
        if (type(response['total_count']) is not int or not isinstance(response['jobs'], list)
                or len(response['jobs']) > 2
                or not all(type(job['run_id']) is int and type(job['run_attempt']) is int
                           for job in response['jobs'])):
            raise inbox.ObservationError('malformed authoritative job identities')
        return response

    return inbox.checker_job(run, jobs)


def _exact_fault(log, number, head, blob, path, base, code):
    if not isinstance(log, str) or len(log) > _LOG_CAP or len(log.encode('utf-8')) > _LOG_CAP:
        raise inbox.ObservationError('unusable check log')
    lines = [inbox.TIMESTAMP.sub('', line.rstrip('\r'), count=1) for line in log.split('\n')
             if inbox.TIMESTAMP.match(line)]
    groups = [i for i, line in enumerate(lines) if line.startswith(inbox.VERDICT_GROUP)]
    if len(groups) != 1:
        raise inbox.ObservationError('missing or ambiguous verdict step')
    start = groups[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith('##[group]')), len(lines))
    lines = lines[start:end]
    if lines.count('##[endgroup]') != 1:
        raise inbox.ObservationError('incomplete verdict step')
    lines = lines[lines.index('##[endgroup]') + 1:]
    verdict = f'VERDICT: FAULT (checker exit {code})'
    if [line for line in lines if line.startswith('VERDICT: ')] != [verdict]:
        return False
    markers = [i for i, line in enumerate(lines) if line.startswith('OUTSIDE ')]
    if len(markers) != 1 or lines.count(_REPORT) != 1:
        raise inbox.ObservationError('missing or ambiguous judged-file report')
    i, j, v = markers[0], lines.index(_REPORT), lines.index(verdict)
    if not i < j or j + 4 >= v or '##[error]Process completed with exit code 3.' not in lines[v + 1:]:
        raise inbox.ObservationError('incomplete checker fault record')
    outside = json.loads(lines[i].removeprefix('OUTSIDE '), object_pairs_hook=hub._object,
                         parse_constant=hub._reject_constant)
    if (not isinstance(outside, dict) or outside.keys() != {
            'pr', 'lemma', 'file', 'kind', 'file_sha256', 'statement_sha256'}
            or not inbox.positive(outside['pr']) or not isinstance(outside['lemma'], str)
            or outside['kind'] not in ('check', 'refute')
            or not all(hub._matches(outside[k], inbox.SHA256, 64)
                       for k in ('file_sha256', 'statement_sha256'))):
        raise inbox.ObservationError('malformed checker fault manifest')
    gap = path.removeprefix(sources.OUTSIDE).removesuffix('.lean').replace('_', '-')
    judged = re.fullmatch(r'pull request: ([1-9][0-9]{0,6})   gap: (\S+)   author \(credit\): (\S+)', lines[j + 1])
    return (judged is not None and (judged[1], judged[2]) == (str(number), gap)
            and (outside['pr'], outside['lemma'], outside['file']) == (number, gap, path)
            and lines[j + 2:j + 5] == [
                f'head commit: {head}   file: {path}   content hash: {blob}',
                f'base commit: {base}   statement sha256: {outside["statement_sha256"]}',
                _REPORT_END])


def pr_fault(number: int, head: str, blob: str, path: str, *, api=None) -> dict | None:
    """Return one exact terminal fault, never a verdict on the proof itself.

    A missing or unrecognized intake marker, newer non-fault marker, incomplete
    attempt, changed PR, or unpinned diagnostic is not evidence. An injected
    API uses repository-relative routes and accepts log=True for the job log.
    """
    if (type(number) is not int or not 0 < number <= 9_999_999
            or not sources._sha(head) or not sources._sha(blob)
            or not hub._matches(path, _ORDINARY_PATH, len(sources.OUTSIDE) + 69)):
        return None
    deadline = time.monotonic() + _PR_BUDGET
    if api is None:
        api = partial(_public_api, deadline=deadline)
    try:
        identity = _pr_identity(api, number)
        if identity[1:] != (head, 'open', 1):
            return None
        files = api(f'pulls/{number}/files?per_page=2')
        if not isinstance(files, list) or len(files) != 1:
            raise inbox.ObservationError('incomplete PR file window')
        if (files[0]['filename'], files[0]['status'], files[0]['sha']) != (path, 'added', blob):
            return None
        hint = _fault_hint(api, number)
        if hint is None:
            return None
        _, code, run_id = hint
        route = f'actions/runs/{run_id}'
        run = api(route)
        if (not isinstance(run, dict) or not inbox.trusted_run(run) or run['id'] != run_id
                or run['run_attempt'] >= _API_LIMIT or not sources._sha(run['head_sha'])):
            return None
        base = run['head_sha']
        workflow = api(f'contents/{inbox.WORKFLOW}?ref={base}')
        if (not isinstance(workflow, dict) or (workflow['type'], workflow['path']) != ('file', inbox.WORKFLOW)
                or workflow['sha'] not in inbox.REVIEWED_WORKFLOW_BLOBS):
            return None
        checked = _checker_job(run, api)
        if checked is None:
            return None
        job, step = checked
        if job['id'] >= _API_LIMIT or step > 100:
            return None
        log = api(f'actions/jobs/{job["id"]}/logs', log=True)
        if not _exact_fault(log, number, head, blob, path, base, code):
            return None
        latest = api(route)
        if (not isinstance(latest, dict) or not inbox.trusted_run(latest)
                or (latest['id'], latest['run_attempt'], latest['head_sha'], latest['run_started_at']) !=
                (run_id, run['run_attempt'], base, run['run_started_at'])
                or _fault_hint(api, number) != hint or _pr_identity(api, number) != identity):
            return None
        if time.monotonic() >= deadline:
            raise inbox.ObservationError('public read budget elapsed')
        return dict(number=number, head=head, kind=_FAULT_CODES[code], ref=f'{job["html_url"]}#step:{step}:1')
    except sources._PRFailure as exc:
        if exc.throttled:
            raise EvidenceThrottled(exc.retry_at) from None
        raise EvidenceUnavailable('public checker fault could not be corroborated') from None
    except (*inbox.FAILED_READ, hub._Invalid, RecursionError):
        raise EvidenceUnavailable('public checker fault could not be corroborated') from None
