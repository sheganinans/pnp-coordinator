"""Bounded accepted Git and advisory public PR observations."""
from collections.abc import Iterator
import email.utils
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from typing import NamedTuple

REPO = 'open-goat/pequalnp-proofs'
GIT_URL = f'https://github.com/{REPO}.git'
API_URL = f'https://api.github.com/repos/{REPO}'

OUTSIDE = 'lean/PEqualNP/Outside/'
PROOF_STEM = r'[a-z0-9]+(?:_[a-z0-9]+)*'
PROOF = re.compile(OUTSIDE + rf'(?:[LR]_{PROOF_STEM}|V_{PROOF_STEM}(?:__k[0-9]+)?)\.lean')
RESEARCH_NOTE = re.compile(r'notes/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.md')
SAFE_PATH = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*')
GAP_HINT = re.compile(r'(?<![A-Za-z0-9_-])[LRV][_-][a-z0-9]+(?:[_-][a-z0-9]+)*'
                      r'(?:[_-]{2}k[0-9]+)?(?![A-Za-z0-9_-])')
SHA = re.compile(r'[0-9a-f]{40}')
REGULAR = (b'100644', b'100755')
TRUSTED_FILES = ('CONTRIBUTING.md', 'AGENTS.md', 'tools/build.sh', 'tools/check-lean.mjs')
TRUSTED_DIRS = ('.github/scripts', '.github/workflows', 'tools/bin', 'lean')
BARE_CONFIG = re.compile(rb'\[core\]\n\trepositoryformatversion = 0\n\tfilemode = (?:true|false)\n\tbare = true\n')
INCOMING = 'refs/frontier/fetched-main'
BOOTSTRAP_COMMITS = 28
MAIN_BATCH_COMMITS = 128
MAIN_BATCHES_PER_SCAN = 8
MAIN_CHANGE_LIMIT = 512
MAIN_PATH_LIMIT = 256
RESEARCH_NOTE_LIMIT = 32
PR_PAGES = 2
PR_PAGE_SIZE = 12
PR_REFRESH_LIMIT = 4
PR_WATCH_LIMIT = 3
PR_GENERAL_LIMIT = 2
PR_BUDGET = 18
PR_BYTES = 2 * 1024 * 1024
PR_TRANSPORT = 'gh'
_PR_ENDPOINT = re.compile(r'/[a-zA-Z0-9_./-]+(?:\?[a-zA-Z0-9_=-]+(?:&[a-zA-Z0-9_=-]+)*)?')


class SourceError(RuntimeError):
    """Redacted archive read failure."""


class _DeltaLimit(SourceError):
    pass


class MainSnapshot(NamedTuple):
    tip: str
    fetched: str
    remaining: int
    changes: list[dict]
    present: dict[str, str]



def is_proof_path(path: str) -> bool:
    return len(path) <= len(OUTSIDE) + 167 and PROOF.fullmatch(path) is not None


def is_research_note(path: str) -> bool:
    """Validate the path of a retained public research note."""
    return RESEARCH_NOTE.fullmatch(path) is not None

def is_frontier_path(path: str) -> bool:
    if path.startswith(OUTSIDE):
        return is_proof_path(path)
    return (len(path) <= 240 and SAFE_PATH.fullmatch(path) is not None
            and not {'.', '..'}.intersection(path.split('/'))
            and (is_research_note(path) or path in TRUSTED_FILES
                 or any(path == root or path.startswith(root + '/') for root in TRUSTED_DIRS)))


def _sha(value) -> bool:
    return isinstance(value, str) and SHA.fullmatch(value) is not None and value != '0' * 40



def _env():
    return dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null',
                XDG_CONFIG_HOME='/dev/null', LC_ALL='C')


def _git(store: Path, *args: str, stdin: bytes = b'', timeout: int = 30, network: bool = False) -> bytes:
    env = dict(_env(), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_ALLOW_PROTOCOL='https' if network else '', GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    command = ['git', '--git-dir', str(store), '--literal-pathspecs',
               '-c', 'core.hooksPath=/dev/null', '-c', 'credential.helper=',
               '-c', 'http.proxy=', '-c', 'http.followRedirects=false',
               '-c', 'http.sslVerify=true', '-c', 'http.lowSpeedLimit=1024',
               '-c', 'http.lowSpeedTime=15', '-c', 'fetch.fsckObjects=true',
               '-c', 'fetch.writeCommitGraph=false', '-c', 'gc.auto=0', *args]
    try:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env, start_new_session=True) as proc:
            try:
                output, _ = proc.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise
            if proc.returncode:
                raise SourceError('accepted Git operation failed')
            return output
    except (OSError, subprocess.TimeoutExpired):
        raise SourceError('accepted Git operation failed') from None


def validate_store(store: Path) -> None:
    """Verify the isolated archive store without initializing it or running Git."""
    try:
        config = store / 'config'
        # The only local config Git may read is the one emitted by our bare init.
        if (store.is_symlink() or config.is_symlink() or not config.is_file()
                or config.stat().st_size > 128 or not BARE_CONFIG.fullmatch(config.read_bytes())):
            raise SourceError('expected an isolated watcher Git store')
        for name in ('commondir', 'gitdir', 'config.worktree', 'shallow', 'info/grafts',
                     'objects/info/alternates', 'objects/info/http-alternates'):
            path = store / name
            if path.exists() or path.is_symlink():
                raise SourceError('watcher Git history is not isolated and complete')
        for name in ('HEAD', 'refs', 'objects', 'objects/info', 'objects/pack'):
            if (store / name).is_symlink():
                raise SourceError('watcher Git store contains redirected data')
    except OSError:
        raise SourceError('cannot open watcher Git store') from None


def _prepare_store(store: Path) -> None:
    try:
        if not store.exists() and not store.is_symlink():
            store.mkdir(mode=0o700)
            _git(store, 'init', '--bare', '--object-format=sha1', '--template=', '--quiet')
    except OSError:
        raise SourceError('cannot create watcher Git store') from None
    validate_store(store)


def _fetch_main(store: Path) -> str:
    # This ref is a transport cache, not the journal's accepted checkpoint.
    _git(store, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head',
         '--no-recurse-submodules', '--no-auto-maintenance',
         GIT_URL, f'+refs/heads/main:{INCOMING}', timeout=120, network=True)
    return _git(store, 'rev-parse', '--verify', INCOMING).decode('ascii').strip()


def _main_changes(raw: bytes) -> list[dict]:
    parts = raw.split(b'\0')
    if parts.pop() or len(parts) % 2:
        raise SourceError('incomplete accepted tree delta')
    changes = []
    for header, name in zip(parts[::2], parts[1::2]):
        path = name.decode('ascii', errors='replace')
        if not is_frontier_path(path):
            continue
        fields = header.split()
        if len(fields) != 5 or fields[4] not in (b'A', b'D', b'M', b'T'):
            raise SourceError('invalid accepted tree delta')
        old, new = fields[0][1:], fields[1]
        if old not in REGULAR and new not in REGULAR:
            continue
        blob = fields[3].decode('ascii') if new in REGULAR else None
        if blob is not None and not _sha(blob):
            raise SourceError('invalid accepted blob identity')
        change = 'removed' if blob is None else 'modified' if old in REGULAR else 'added'
        changes.append(dict(path=path, change=change, blob=blob))
        if len(changes) > MAIN_CHANGE_LIMIT:
            raise _DeltaLimit('accepted tree delta exceeds the observation bound')
    return changes


def main_snapshots(store: Path, previous: str | None, paths: set[str]) -> Iterator[MainSnapshot]:
    """Fetch once, then yield bounded, ordered main checkpoints."""
    if previous is not None and not _sha(previous):
        raise SourceError('invalid accepted checkpoint')
    if len(paths) > MAIN_PATH_LIMIT or not all(map(is_frontier_path, paths)):
        raise SourceError('invalid or excessive accepted watch paths')
    _prepare_store(store)
    tip = _fetch_main(store)
    if not _sha(tip) or _git(store, 'cat-file', '-t', tip) != b'commit\n':
        raise SourceError('fetched main does not name an exact commit')
    if previous is None:
        recent = _git(store, 'rev-list', '--first-parent', f'--max-count={BOOTSTRAP_COMMITS + 1}',
                      tip).decode('ascii').splitlines()
        if not recent or recent[0] != tip or not all(map(_sha, recent)):
            raise SourceError('incomplete accepted bootstrap history')
        baseline = recent[-1] if len(recent) == BOOTSTRAP_COMMITS + 1 else EMPTY_TREE
        yield _snapshot(store, tip, tip, 0, _delta(store, baseline, tip), paths)
        return
    if previous == tip:
        yield _snapshot(store, tip, tip, 0, [], paths)
        return
    try:
        _git(store, 'merge-base', '--is-ancestor', previous, tip)
    except SourceError:
        raise SourceError('accepted history is not a provable fast-forward') from None
    history = ('--first-parent', '--ancestry-path', f'{previous}..{tip}')
    remaining = int(_git(store, 'rev-list', '--count', *history))
    window = min(remaining, MAIN_BATCH_COMMITS * MAIN_BATCHES_PER_SCAN)
    commits = _git(store, 'rev-list', '--reverse', f'--skip={remaining - window}',
                   f'--max-count={window}', *history).decode('ascii').splitlines()
    if not commits or len(commits) != window or not all(map(_sha, commits)):
        raise SourceError('incomplete accepted catch-up history')
    baseline = previous
    offset = 0
    for _ in range(MAIN_BATCHES_PER_SCAN):
        if offset == len(commits):
            break
        size = min(MAIN_BATCH_COMMITS, len(commits) - offset)
        while True:
            checkpoint = commits[offset + size - 1]
            try:
                changes = _delta(store, baseline, checkpoint)
            except _DeltaLimit:
                if size == 1:
                    raise
                size //= 2
            else:
                break
        _git(store, 'rev-list', '--objects', '--quiet', f'{baseline}..{checkpoint}')
        remaining -= size
        yield _snapshot(store, checkpoint, tip, remaining, changes, paths)
        baseline = checkpoint
        offset += size


def _delta(store, baseline, tip):
    return _main_changes(
        _git(store, 'diff-tree', '-r', '--raw', '-z', '--no-commit-id', '--no-renames',
             '--no-abbrev', baseline, tip, '--', *TRUSTED_FILES, *TRUSTED_DIRS, 'notes/'))


def _snapshot(store, checkpoint, fetched, remaining, changes, paths):
    present = _present(store, checkpoint, paths)
    _verify_blobs(store, changes, present)
    return MainSnapshot(checkpoint, fetched, remaining, changes, present)


def _present(store, tip, paths):
    current = {}
    # Seed notes that predate this watcher (or the research-note cutover), without resetting the Git cursor.
    raw = _git(store, 'ls-tree', '-r', '-z', '--full-tree', tip, '--', *sorted(paths), 'notes/')
    note_count = 0
    for record in raw.rstrip(b'\0').split(b'\0') if raw else ():
        identity, _, name = record.partition(b'\t')
        path = name.decode('ascii', errors='replace')
        if is_research_note(path):
            note_count += 1
            if note_count > RESEARCH_NOTE_LIMIT:
                raise SourceError('published research-note inventory exceeds its bound')
        elif path not in paths:
            continue
        mode, kind, oid = identity.split()
        if mode in REGULAR:
            blob = oid.decode('ascii')
            if kind != b'blob' or not _sha(blob):
                raise SourceError('invalid watched blob identity')
            current[path] = blob
    return current


def _verify_blobs(store, changes, current):
    blobs = sorted(set(current.values()).union(row['blob'] for row in changes if row['blob']))
    if blobs:
        batch = ''.join(f'{blob}\n' for blob in blobs).encode('ascii')
        found = _git(store, 'cat-file', '--batch-check=%(objectname) %(objecttype)', stdin=batch)
        if found != ''.join(f'{blob} blob\n' for blob in blobs).encode('ascii'):
            raise SourceError('accepted tree references missing or invalid blobs')


class _PRFailure(Exception):
    def __init__(self, retry_at: int | None = None, throttled: bool = False):
        self.retry_at = retry_at
        self.throttled = throttled


def _retry_at(retry: bytes, remaining: bytes, reset: bytes) -> int | None:
    now = int(time.time())
    if 0 < len(retry) <= 9 and retry.isdigit():
        return now + int(retry)
    if retry:
        try:
            return max(now, int(email.utils.parsedate_to_datetime(retry.decode('ascii')).timestamp()))
        except (OSError, OverflowError, ValueError):
            pass
    if remaining == b'0' and 0 < len(reset) <= 11 and reset.isdigit():
        return max(now, int(reset))
    return None


def _pr_get(endpoint: str, deadline: float):
    # Reuse the bounded runner and owner gh environment used by the feedback
    # reader. Keep that environment out of the Git mirror and worker sandboxes.
    import lifecycle_publish as publish

    remaining = deadline - time.monotonic()
    path = endpoint.partition('?')[0]
    if (remaining <= 0.1 or len(endpoint) > 512 or not _PR_ENDPOINT.fullmatch(endpoint)
            or set(path[1:].split('/')).intersection(('', '.', '..'))):
        raise _PRFailure()
    try:
        code, raw, _ = publish._exec(
            [publish._tool('gh'), 'api', '--hostname', 'github.com', '--method', 'GET', '--include',
             '--header', 'Accept: application/vnd.github+json', '--header', 'X-GitHub-Api-Version: 2022-11-28',
             f'repos/{REPO}{endpoint}'],
            'GitHub read', publish._network_env(github=True), cwd=publish.ROOT,
            deadline=min(4.0, remaining), output_limit=PR_BYTES + 16384)
        headers, separator, body = raw.partition(b'\r\n\r\n')
        if not separator:
            headers, separator, body = raw.partition(b'\n\n')
        lines = headers.splitlines()
        status = re.fullmatch(rb'HTTP/[0-9.]+ ([0-9]{3})(?: [^\r\n]*)?', lines[0]) if lines else None
        if not separator or not status or len(headers) > 16384 or len(body) > PR_BYTES:
            raise _PRFailure()
        if status[1] in (b'403', b'429'):
            fields = {}
            for line in lines[1:]:
                key, separator, value = line.partition(b':')
                if separator:
                    fields[key.lower()] = value.strip()
            retry = _retry_at(fields.get(b'retry-after', b''), fields.get(b'x-ratelimit-remaining', b''),
                              fields.get(b'x-ratelimit-reset', b''))
            # A permission 403 is not a quota signal. GitHub can return a
            # secondary limit without response headers that name a reset.
            try:
                error = json.loads(body)
            except (ValueError, RecursionError):
                error = None
            message = error.get('message') if isinstance(error, dict) else None
            throttled = (status[1] == b'429' or fields.get(b'x-ratelimit-remaining') == b'0'
                         or retry is not None or isinstance(message, str) and 'rate limit' in message.lower())
            raise _PRFailure(retry, throttled=throttled)
        if code != 0 or status[1] != b'200':
            raise _PRFailure()
        return json.loads(body)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, publish.PublishError):
        raise _PRFailure() from None


def _number(value) -> bool:
    return type(value) is int and 0 < value < 2**31


def _pr_pin(data, number):
    if type(data['number']) is not int or data['number'] != number:
        raise _PRFailure()
    base = data['base']
    target = base['repo']['full_name'], base['ref'], base['sha']
    head, state, merged, count = data['head']['sha'], data['state'], data['merged'], data['changed_files']
    if (not all(isinstance(v, str) and 0 < len(v) <= 255 for v in target[:2])
            or not _sha(target[2]) or not _sha(head) or state not in ('open', 'closed')
            or type(merged) is not bool or (merged and state != 'closed')
            or type(count) is not int or count < 0):
        raise _PRFailure()
    return target, head, 'merged' if merged else state, count


def _inspect_pr(get, number):
    endpoint = f'/pulls/{number}'
    try:
        pin = _pr_pin(get(endpoint), number)
        files = get(endpoint + '/files?per_page=2')
        if _pr_pin(get(endpoint), number) != pin:
            raise _PRFailure()
        target, head, state, count = pin
        if not isinstance(files, list) or len(files) != min(count, 2):
            raise _PRFailure()
        if target[:2] == (REPO, 'main') and count == 1:
            path, status = files[0]['filename'], files[0]['status']
            if (not isinstance(path, str) or not path
                    or status not in ('added', 'removed', 'modified', 'renamed', 'copied', 'changed', 'unchanged')):
                raise _PRFailure()
            if status == 'added' and is_proof_path(path):
                blob = files[0]['sha']
                if not _sha(blob):
                    raise _PRFailure()
                return head, state, path, blob
        return head, state, None, None
    except (KeyError, TypeError):
        raise _PRFailure() from None


def pr_snapshot(paths: set[str], tracked: dict[int, str]) -> tuple[list[dict], dict]:
    """Sample recent PRs; only direct corroboration can create or invalidate advice."""
    deadline = time.monotonic() + PR_BUDGET
    watched = {p for p in paths if is_proof_path(p)}
    # A title/ref may name the V gap, without the filename's specific cut bound.
    hints = {p[len(OUTSIDE):-5].partition('__k')[0] for p in watched}
    prior = sorted(n for n, p in tracked.items() if _number(n) and is_proof_path(p))
    # No absence inference for skipped rows. Rotate a capped set across five-minute slots.
    offset = (int(time.time()) // 300 * PR_REFRESH_LIMIT) % len(prior) if prior else 0
    refresh = (prior[offset:] + prior[:offset])[:PR_REFRESH_LIMIT]
    info = dict(pages=0, listed=0, recheck_skipped=len(prior) - len(refresh),
                rechecked=0, shortlist_skipped=0, errors=0)
    rows = []
    seen = set(refresh)
    throttled = False
    successes = 0

    def get(endpoint):
        nonlocal throttled
        if throttled:
            raise _PRFailure()
        try:
            return _pr_get(endpoint, deadline)
        except _PRFailure as exc:
            throttled = exc.throttled
            if exc.retry_at is not None:
                info['retry_at'] = exc.retry_at
            raise

    def emit(number, path, state, head=None, blob=None):
        rows.append(dict(number=number, path=path, state=state, head=head, blob=blob,
                         attribution='unknown'))

    def observe(number, old=None, general=False):
        nonlocal successes
        try:
            head, state, path, blob = _inspect_pr(get, number)
        except _PRFailure:
            info['errors'] += 1
            if old is not None:
                emit(number, old, 'unavailable')
            return
        successes += 1
        if old is not None:
            info['rechecked'] += 1
            if old != path:
                emit(number, old, 'invalidated', head)
        if path is not None and (path == old or general or path in watched):
            emit(number, path, state, head, blob)

    for number in refresh:
        observe(number, tracked[number])

    shortlist = []
    general = []
    for page in range(1, PR_PAGES + 1):
        try:
            listing = get('/pulls?state=all&base=main&sort=updated&direction=desc'
                          f'&per_page={PR_PAGE_SIZE}&page={page}')
            if not isinstance(listing, list) or len(listing) > PR_PAGE_SIZE:
                raise _PRFailure()
        except _PRFailure:
            info['errors'] += 1
            break
        successes += 1
        info['pages'] += 1
        info['listed'] += len(listing)
        for data in listing:
            if not isinstance(data, dict) or not _number(data.get('number')):
                info['errors'] += 1
                continue
            number = data['number']
            if number in seen or number in tracked:
                continue
            seen.add(number)
            head = data.get('head')
            labels = data.get('title'), head.get('ref') if isinstance(head, dict) else None
            if any(match[0].replace('-', '_').partition('__k')[0] in hints
                   for label in labels if isinstance(label, str)
                   for match in GAP_HINT.finditer(label[:512])):
                shortlist.append(number)
            else:
                general.append(number)
        if len(listing) < PR_PAGE_SIZE:
            break

    info['shortlist_skipped'] = max(0, len(shortlist) - PR_WATCH_LIMIT)
    for number in shortlist[:PR_WATCH_LIMIT]:
        observe(number)
    for number in general[:PR_GENERAL_LIMIT]:
        observe(number, general=True)

    status = ('unavailable' if not successes else 'partial'
              if info['errors'] or info['recheck_skipped'] or info['shortlist_skipped'] else 'sampled')
    return rows, dict(info, status=status)


