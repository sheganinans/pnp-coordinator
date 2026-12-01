"""Collect typed public hub metadata; never make it proof or acceptance evidence."""

from datetime import datetime
from hashlib import sha256
import json
import os
import re
import subprocess
import time
from typing import TypeGuard
from urllib.parse import quote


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

LIVE_SOURCE = 'hub-live-advisory'
LIVE_URL = _ORIGIN + 'live.json'
LIVE_LIMIT = 40
LIVE_MAX_AGE = 900
_LIVE_BYTES = 1024 * 1024
_LIVE_ROWS = 256
_LIVE_SEAT = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
_LIVE_AT = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z', re.ASCII)
_LIVE_SCRIPTS = frozenset(('intake', 'seat-intake-1', 'seat-ops-1'))
_LIVE_SCRIPT_TEXT = re.compile(r'^\S+ \(no agent\):')
_LIVE_LEMMA_REF = re.compile(r'\bL-[a-z0-9]{1,12}-[0-9]{3,9}\b')


class _Invalid(Exception):
    """Unusable upstream input; the detail is deliberately not reported."""


def _fetch(ref: str, cap: int, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining < 0.1:
        raise _Invalid()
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
    except (OSError, subprocess.SubprocessError):
        raise _Invalid() from None
    if result.returncode or len(result.stdout) > cap + 4 or not result.stdout.endswith(b'\n200'):
        raise _Invalid()
    return result.stdout[:-4]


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


def _live_epoch(value):
    if not _matches(value, _LIVE_AT, 27):
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def live_snapshot(*, now: float, checkpoint_at: str | None = None) -> tuple[list[dict], dict]:
    """Fetch one bounded producer frame, then extract only public link metadata."""
    deadline = time.monotonic() + 4.0
    try:
        data = _document(_fetch('live.json', _LIVE_BYTES, deadline), deadline)
        messages = _records(data, 'messages', _LIVE_ROWS)
        at = data.get('at')
        produced = _live_epoch(at)
        if produced is None or produced > now + 60:
            raise _Invalid()
        paused = data.get('text_off')
        if paused is not None and type(paused) is not bool:
            raise _Invalid()
    except _Invalid:
        return [], {'status': 'unavailable', 'coverage': 'unknown', 'source_url': LIVE_URL}
    earlier = _live_epoch(checkpoint_at)
    info = {'producer_at': at, 'producer_epoch': produced, 'source_url': LIVE_URL,
            'coverage': 'filtered', 'published_rows': len(messages)}
    for key in ('not_shown_last_hour', 'dropped_last_hour'):
        value = data.get(key)
        info[key] = value if _count(value) else None
    if now - produced > LIVE_MAX_AGE or (earlier is not None and produced < earlier):
        return [], info | {'status': 'stale'}
    if paused:
        return [], info | {'status': 'paused'}

    # Match inside.js agentsTalking/latestTalking for well-formed public rows.
    # The source does the publication filtering. Never read withheld content.
    talking, invalid, scripts = [], 0, 0
    for msg in messages:
        if not isinstance(msg, dict):
            invalid += 1
            continue
        sender, recipient, text = (msg.get(k) for k in ('from', 'to', 'text'))
        msg_at = msg.get('at')
        stamp = _live_epoch(msg_at)
        if (not _matches(sender, _LIVE_SEAT, 64) or not _matches(recipient, _LIVE_SEAT, 64)
                or not isinstance(text, str) or len(text) > 8192 or stamp is None or stamp > produced):
            invalid += 1
            continue
        if sender in _LIVE_SCRIPTS or recipient in _LIVE_SCRIPTS or _LIVE_SCRIPT_TEXT.match(text):
            scripts += 1
            continue
        talking.append((stamp, msg_at, sender, recipient, text))
    talking.sort(key=lambda row: row[0], reverse=True)
    chosen = {}
    for _, msg_at, sender, recipient, text in talking[:LIVE_LIMIT]:
        # Frontend list identity is (at, from, to), never wording or polling time.
        key = f'{msg_at} {sender} {recipient}'
        ident = sha256(key.encode('ascii')).hexdigest()
        chosen.setdefault(ident, {
            'id': ident, 'at': msg_at, 'from': sender, 'to': recipient, 'authority': 'advisory',
            'url': 'https://pequalnp.com/pnp/live#m=' + quote(f'{msg_at}~{sender}', safe='~'),
            'lemma_ids': list(dict.fromkeys(_LIVE_LEMMA_REF.findall(text)))[:8],
        })
    if time.monotonic() >= deadline:
        return [], {'status': 'unavailable', 'coverage': 'unknown', 'source_url': LIVE_URL}
    return list(reversed(chosen.values())), info | {
        'status': 'current', 'script_filtered': scripts, 'invalid_rows': invalid,
        'site_window_omitted': max(0, len(talking) - LIVE_LIMIT), 'selected': len(chosen),
    }
