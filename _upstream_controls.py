"""Trusted accepted-ref and unauthenticated, read-only desk observations."""
from dataclasses import dataclass
import fcntl
from functools import lru_cache
import json
import os
import re
import shutil
import subprocess
import time


UPSTREAM = 'https://github.com/open-goat/pequalnp-proofs.git'
UPSTREAM_REF = 'refs/remotes/upstream/main'
FETCH_TIMEOUT = 15
STEP_TIMEOUT = 10
STEP_LIMIT = 16 * 1024
SHA = re.compile(rb'[a-f0-9]{40}\n')


@dataclass(frozen=True)
class Accepted:
    sha: str
    stopped: bool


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


def pinned_proof_blobs(work, pin, paths):
    """Inspect exact canonical proof paths at an already trusted accepted pin."""
    base = _base(work)
    paths = set(paths)
    if (base is None or not re.fullmatch(r"[a-f0-9]{40}", pin)
            or any(not re.fullmatch(r"lean/PEqualNP/Outside/[LRV]_[a-z0-9_]+\.lean", p) for p in paths)):
        raise ValueError("expected a trusted proof checkout, exact pin and canonical proof paths")
    if not paths:
        return {}
    blobs = {}
    for entry in _git(base, "ls-tree", "-z", "--full-tree", pin, "--", *sorted(paths)).split(b"\0"):
        if not entry:
            continue
        fields, filename = entry.decode("ascii").split("\t", 1)
        mode, kind, blob = fields.split()
        if (filename not in paths or mode not in ("100644", "100755") or kind != "blob"
                or not re.fullmatch(r"[a-f0-9]{40}", blob)):
            raise ValueError("unexpected entry at a canonical proof path")
        blobs[filename] = blob
    return blobs


def terminal_step(gap):
    """Confirm only the observed exact-gap terminal state. All other responses fail open."""
    tool = shutil.which('curl')
    if (tool is None or not isinstance(gap, str) or len(gap) > 160
            or not re.fullmatch(r'L-[a-z0-9]+(?:-[a-z0-9]+)+', gap)):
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
