"""Trusted accepted-ref and unauthenticated, read-only desk observations."""
from dataclasses import dataclass
from datetime import datetime
import fcntl
from functools import lru_cache
from hashlib import sha256
import json
import os
import re
import shutil
import subprocess
import time
from uuid import UUID


UPSTREAM = 'https://github.com/open-goat/pequalnp-proofs.git'
UPSTREAM_REF = 'refs/remotes/upstream/main'
FETCH_TIMEOUT = 15
STEP_TIMEOUT = 10
STEP_LIMIT = 16 * 1024
REFUTE_ROW_URL = 'https://pequalnp-desk.pequalnp.workers.dev/desk/row'
ROW_TIMEOUT = 20
ROW_LIMIT = 1_000_000
ROW_FIELDS = ('id', 'file', 'module', 'statement', 'imports')
GAP_ID = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
IMPORT = re.compile(r'PEqualNP(?:\.[A-Za-z][A-Za-z0-9_]*)+')
SHA = re.compile(rb'[a-f0-9]{40}\n')


@dataclass(frozen=True)
class Accepted:
    sha: str
    stopped: bool


@dataclass(frozen=True)
class RefuteBinding:
    mode: str
    receipt_sha: str
    row_sha: str
    observed_at: float


def _base(work):
    base = work / 'proofs'
    git_dir = base / '.git'
    return base if git_dir.is_dir() and git_dir.resolve() == git_dir else None


def available(work):
    try:
        return _base(work) is not None
    except (OSError, RuntimeError):
        return False


def _git(base, *args, timeout=2):
    tool = shutil.which('git')
    if tool is None:
        raise OSError('Git unavailable')
    return subprocess.check_output(
        [tool, '-C', base, *args], stderr=subprocess.DEVNULL, timeout=timeout,
        env={'PATH': os.environ.get('PATH', ''), 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
             'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
             'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0'})


@lru_cache(maxsize=64)
def _root_stop(base, sha):
    # The literal root entry is the notice; never read a worktree or interpret its contents.
    return _git(base, 'ls-tree', '-z', '--full-tree', sha, '--', 'STOP').endswith(b'\tSTOP\0')


def accepted(work):
    """The exact local accepted commit, or None if it could not be checked."""
    try:
        base = _base(work)
        if base is None:
            return None
        raw = _git(base, 'rev-parse', '--verify', f'{UPSTREAM_REF}^{{commit}}')
        if SHA.fullmatch(raw):
            sha = raw[:-1].decode('ascii')
            return Accepted(sha, _root_stop(base, sha))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def refresh(work):
    """Try one bounded public fetch; never wait on the proof fetch lock or hold a desk lock."""
    try:
        base = _base(work)
        if base is None:
            return None
        deadline = time.monotonic() + FETCH_TIMEOUT
        with os.fdopen(os.open(work / 'upstream-fetch.lock', os.O_APPEND | os.O_WRONLY | os.O_CREAT
                               | os.O_NOFOLLOW, 0o600), 'ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if _git(base, 'ls-remote', '--get-url', UPSTREAM).strip() != UPSTREAM.encode('ascii'):
                return None
            _git(base, '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
                 '-c', 'http.followRedirects=false', '-c', 'http.sslVerify=true', '-c', 'credential.helper=',
                 'fetch', '--no-write-fetch-head', '--no-tags', '--no-recurse-submodules', '--no-auto-gc',
                 UPSTREAM, f'refs/heads/main:{UPSTREAM_REF}', timeout=max(0, deadline - time.monotonic()))
            return accepted(work)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def terminal_step(gap):
    """Confirm only the observed exact-gap terminal state. All other responses fail open."""
    tool = shutil.which('curl')
    if (tool is None or not isinstance(gap, str) or len(gap) > 160
            or not GAP_ID.fullmatch(gap)):
        return False
    try:
        output = subprocess.check_output(
            [tool, '-q', '--proto', '=https', '--silent', '--fail', '--max-time', str(STEP_TIMEOUT),
             '--max-filesize', str(STEP_LIMIT), '--get', '--data-urlencode', f'gap={gap}',
             '--write-out', '\n%{response_code}', 'https://pequalnp.com/desk/step'],
            stderr=subprocess.DEVNULL, env={'PATH': os.environ.get('PATH', '')}, timeout=STEP_TIMEOUT + 1)
        body, _, status = output.rpartition(b'\n')
        if status == b'200' and len(body) <= STEP_LIMIT:
            data = json.loads(body)
            return isinstance(data, dict) and data.get('gap') == gap and data.get('state') == 'not_open'
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        pass
    return False


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError('invalid JSON constant')


def _row_json(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant)


def _receipt_row(receipt):
    if not isinstance(receipt, bytes) or not 0 < len(receipt) <= ROW_LIMIT:
        raise ValueError('invalid refute receipt')
    data = _row_json(receipt)
    if not isinstance(data, dict):
        raise ValueError('invalid refute receipt')
    row, lease = data['gap'], data['lease']
    if not isinstance(row, dict) or row.get('kind') != 'refute' or not isinstance(lease, dict):
        raise ValueError('invalid refute receipt')
    token = lease['id']
    if (not isinstance(token, str) or str(UUID(token)) != token
            or datetime.fromisoformat(lease['expires_at']).tzinfo is None):
        raise ValueError('invalid refute receipt')
    gap = row['id']
    if not isinstance(gap, str) or len(gap) > 160 or not GAP_ID.fullmatch(gap):
        raise ValueError('invalid refute receipt')
    stem = gap.replace('-', '_')
    statement, imports = row['statement'], row['imports']
    if (row['file'] != f'lean/PEqualNP/Outside/{stem}.lean' or row['module'] != f'PEqualNP.Outside.{stem}'
            or not isinstance(statement, str) or not statement.strip() or '\0' in statement
            or not isinstance(imports, list)
            or not all(isinstance(item, str) and IMPORT.fullmatch(item) for item in imports)):
        raise ValueError('invalid refute receipt')
    statement.encode('utf-8')
    return {key: row[key] for key in ROW_FIELDS}


def _fetch_refute_row(gap):
    tool = shutil.which('curl')
    if tool is None:
        raise ValueError('authoritative refute row unavailable')
    with subprocess.Popen(
            [tool, '-q', '--proto', '=https', '--silent', '--fail', '--max-time', str(ROW_TIMEOUT),
             '--max-redirs', '0', '--max-filesize', str(ROW_LIMIT), '--write-out', '\n%{response_code}',
             f'{REFUTE_ROW_URL}?gap={gap}'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={'PATH': os.environ.get('PATH', '')}) as proc:
        try:
            # Cap the pipe too: older curl versions only enforce max-filesize on known lengths.
            assert proc.stdout is not None
            output = proc.stdout.read(ROW_LIMIT + 5)
            if len(output) > ROW_LIMIT + 4 or proc.wait(timeout=1) != 0:
                raise ValueError('authoritative refute row unavailable')
        finally:
            if proc.poll() is None:
                proc.kill()
    body, separator, status = output.rpartition(b'\n')
    if not separator or status != b'200':
        raise ValueError('authoritative refute row unavailable')
    return body


def observe_search(expected):
    """Check a prepared shard's exact canonical witness assignment against the checker row."""
    gap = expected['id']
    if not isinstance(gap, str) or len(gap) > 160 or not GAP_ID.fullmatch(gap):
        raise ValueError('invalid search assignment')
    try:
        data = _row_json(_fetch_refute_row(gap))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ValueError('authoritative search row unavailable or malformed') from None
    rows = data.get('gaps') if isinstance(data, dict) else None
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or data.get('checked', []) != [] or data.get('withdrawn', []) not in ([], {})
            or any(data.get(key, False) is not False for key in ('halt', 'halted', 'stop', 'stopped', 'error'))):
        raise ValueError('authoritative search row is not uniquely open')
    row = rows[0]
    if (row.get('kind', 'check') != 'check'
            or any(row.get(key) != expected[key] for key in ROW_FIELDS)
            or ('shard_spec' in row and row['shard_spec'] != expected['shard_spec'])):
        raise ValueError('authoritative checker row conflicts with the search witness assignment')
    material = json.dumps({key: row[key] for key in ROW_FIELDS} | {'kind': 'check'},
                          sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return sha256(material).hexdigest()


def observe_refute(receipt: bytes) -> RefuteBinding:
    """Bind an exact refute intake receipt to the authoritative checker's open desk row."""
    try:
        expected = _receipt_row(receipt)
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValueError('invalid refute receipt') from None
    try:
        data = _row_json(_fetch_refute_row(expected['id']))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ValueError('authoritative refute row unavailable or malformed') from None
    rows = data.get('gaps') if isinstance(data, dict) else None
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or data.get('checked', []) != [] or data.get('withdrawn', []) not in ([], {})
            or any(data.get(key, False) is not False for key in ('halt', 'halted', 'stop', 'stopped', 'error'))):
        raise ValueError('authoritative refute row is not uniquely open')
    row = rows[0]
    if any(row.get(key) != value for key, value in expected.items()):
        raise ValueError('authoritative refute row does not match the receipt')
    mode = row.get('kind', 'check')
    if mode not in ('check', 'refute'):
        raise ValueError('authoritative refute row has unknown checker mode')
    material = json.dumps(dict(expected, kind=mode), sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False).encode('utf-8')
    return RefuteBinding(mode, sha256(receipt).hexdigest(), sha256(material).hexdigest(), time.time())
