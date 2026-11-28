"""Collect typed public hub metadata; never make it proof or acceptance evidence."""

from hashlib import sha256
import json
import os
import re
import subprocess
import time
from typing import TypeGuard


_ORIGIN = 'https://data.pequalnp.com/'
_LAYOUT = 'pnp-export/2'
_HEAD = 'head.json'
_HEAD_BYTES = 32 * 1024
_BUDGET = 12.0
_VERSION = re.compile(r'[0-9a-f]{16}')
_PROGRAM = re.compile(r'[a-z][a-z0-9]{0,15}(?:_[a-z0-9]{1,15})*')
_KEY = re.compile(r'[a-z][a-z0-9]{0,11}')
_SLUG = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')
_LEMMA = re.compile(r'L-[a-z0-9]{1,12}-[0-9]{1,9}')
_BASE_COUNTS = ('checked', 'in_work', 'conjecture', 'refuted', 'blocked')
_EXTRA_COUNTS = ('retired', 'not_faithful')
_APPROACH_STATES = ('live', 'support', 'stopped', 'dormant')


class _Invalid(Exception):
    """Unusable upstream input; the detail is deliberately not reported."""


class _FetchFailed(_Invalid):
    """Only the bounded transport classification, never bytes or stderr."""

    def __init__(self, reason: str, status: int | None = None):
        self.reason = reason
        self.status = status


def _fetch(ref: str, cap: int, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining < 0.1:
        raise _FetchFailed('budget')
    limit = min(4.0, remaining)
    try:
        result = subprocess.run(
            ['curl', '-q', '--silent', '--fail', '--globoff', '--proto', '=https',
             '--noproxy', '*', '--max-redirs', '0', '--connect-timeout', '3',
             '--max-time', f'{limit:.3f}',
             '--max-filesize', str(cap), '--header', 'Accept: application/json',
             '--write-out', '\n%{response_code}', _ORIGIN + ref], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null',
                     XDG_CONFIG_HOME='/dev/null', LC_ALL='C'),
            timeout=min(remaining, limit + 0.25), check=False)
    except subprocess.TimeoutExpired:
        raise _FetchFailed('timeout') from None
    except (OSError, subprocess.SubprocessError):
        raise _FetchFailed('local-error') from None
    if not result.returncode and len(result.stdout) <= cap + 4 and result.stdout.endswith(b'\n200'):
        return result.stdout[:-4]
    suffix = result.stdout[-4:]
    status = int(suffix[1:]) if re.fullmatch(rb'\n[1-5][0-9]{2}', suffix) else None
    if result.returncode == 28:
        reason = 'timeout'
    elif result.returncode == 63 or len(result.stdout) > cap + 4:
        reason = 'size-limit'
    elif status is not None and status != 200:
        reason = 'http-status'
    else:
        reason = 'transport'
    raise _FetchFailed(reason, status)


def _object(pairs) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _Invalid()
    return result


def _reject_constant(_value):
    raise _Invalid()


def _document(body: bytes, deadline: float) -> dict:
    try:
        data = json.loads(body.decode('utf-8'), object_pairs_hook=_object,
                          parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise _Invalid() from None
    if not isinstance(data, dict) or time.monotonic() >= deadline:
        raise _Invalid()
    return data


def _matches(value, regex: re.Pattern[str], cap: int) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) <= cap and regex.fullmatch(value) is not None


def _records(data: dict, field: str, cap: int) -> list:
    rows = data.get(field)
    if not isinstance(rows, list) or len(rows) > cap:
        raise _Invalid()
    return rows


def _count(value) -> bool:
    return type(value) is int and 0 <= value < 2**31


def _map(data: dict) -> dict:
    program_ids, program_keys, approach_ids = set(), set(), set()
    programs, approaches = [], []
    for row in _records(data, 'programs', 16):
        if not isinstance(row, dict):
            raise _Invalid()
        ident, key, counts = row.get('id'), row.get('key'), row.get('counts')
        if (not _matches(ident, _PROGRAM, 40) or not _matches(key, _KEY, 12)
                or ident in program_ids or key in program_keys or not isinstance(counts, dict)
                or any(not _count(counts.get(name)) for name in _BASE_COUNTS)
                or any(name in counts and not _count(counts[name]) for name in _EXTRA_COUNTS)):
            raise _Invalid()
        program_ids.add(ident)
        program_keys.add(key)
        programs.append({'id': ident, 'key': key, 'counts': {
            name: counts[name] for name in _BASE_COUNTS + _EXTRA_COUNTS if name in counts}})
    for row in _records(data, 'attack', 64):
        if not isinstance(row, dict):
            raise _Invalid()
        ident, program, state = row.get('id'), row.get('program'), row.get('status')
        if (not _matches(ident, _SLUG, 40) or ident in approach_ids
                or not isinstance(program, str) or program not in program_ids
                or state not in _APPROACH_STATES):
            raise _Invalid()
        approach_ids.add(ident)
        approaches.append({'id': ident, 'program': program, 'state': state})
    return {'programs': programs, 'approaches': approaches}


def _graveyard(data: dict) -> dict:
    entries = _records(data, 'entries', 20_000)
    ids, sample = set(), []
    for row in entries:
        if not isinstance(row, list) or len(row) != 5:
            raise _Invalid()
        ident, state = row[0], row[1]
        if not _matches(ident, _LEMMA, 24) or ident in ids or state != 'r':
            raise _Invalid()
        ids.add(ident)
        if len(sample) < 16:
            sample.append({'id': ident, 'state': state})
    return {'count': len(entries), 'sample': sample}


def _papers(data: dict) -> dict:
    ids, papers = set(), []
    for row in _records(data, 'papers', 64):
        if not isinstance(row, dict):
            raise _Invalid()
        ident, state = row.get('id'), row.get('state')
        if not _matches(ident, _SLUG, 40) or ident in ids or state != 'published':
            raise _Invalid()
        ids.add(ident)
        papers.append({'id': ident, 'state': state})
    return {'papers': papers}


# One request per key, with independent caps (2,784 KiB of response bodies total).
_RESOURCES = {
    'map': (re.compile(r'data/map/overview\.[0-9a-f]{12}\.json'), 192 * 1024, _map),
    'graveyard': (re.compile(r'data/graveyard\.[0-9a-f]{12}\.json'), 2048 * 1024, _graveyard),
    'papers': (re.compile(r'data/papers\.[0-9a-f]{12}\.json'), 512 * 1024, _papers),
}


def snapshot(known: dict[str, str]) -> tuple[list[dict], dict]:
    """Return only changed, validated rows; absent rows never evict a journal entry."""
    deadline = time.monotonic() + _BUDGET
    try:
        head = _document(_fetch(_HEAD, _HEAD_BYTES, deadline), deadline)
        files, version = head.get('files'), head.get('version')
        if head.get('layout') != _LAYOUT or not isinstance(files, dict) or not _matches(version, _VERSION, 16):
            raise _Invalid()
    except _Invalid:
        return [], {'status': 'unavailable', 'failed': list(_RESOURCES)}

    rows, failed = [], []
    for resource, (pattern, cap, project) in _RESOURCES.items():
        ref = files.get(resource)
        if not _matches(ref, pattern, 64):
            failed.append(resource)
            continue
        if known.get(resource) == ref:
            continue
        try:
            body = _fetch(ref, cap, deadline)
            summary = project(_document(body, deadline))
            digest = sha256(body).hexdigest()
            if time.monotonic() >= deadline:
                raise _Invalid()
        except _Invalid:
            failed.append(resource)
            continue
        rows.append({'resource': resource, 'ref': ref, 'summary': summary, 'sha256': digest})

    status = 'unavailable' if len(failed) == len(_RESOURCES) else 'partial' if failed else 'current'
    return rows, {'status': status, 'failed': failed, 'version': version}
