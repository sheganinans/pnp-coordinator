"""Read public desk observations without touching lease state or authority."""
import fcntl
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
from tempfile import NamedTemporaryFile
import time

import desk_opportunity_store as archive
from frontier import proof_path
from frontier_grants import project_target, valid_gap


_ORIGIN = 'https://pequalnp.com'
_BOARD_TIME, _BOARD_BYTES = 40, 4 * 1024 * 1024
_ROW_TIME, _ROW_BYTES = 12, 1024 * 1024
_STATUS = b'\n200'


def _get(path: str, timeout: int, cap: int) -> bytes:
    # Accept identity only: do not let an HTTP content encoding expand the bounded body.
    # Enforce the cap at the pipe too, independently of the curl version and Content-Length.
    deadline = time.monotonic() + timeout
    args = ['curl', '-q', '--proto', '=https', '--noproxy', '*', '--silent', '--fail',
            '--globoff', '--max-redirs', '0', '--retry', '0', '--max-time', str(timeout),
            '--max-filesize', str(cap), '--header', 'Accept: application/json',
            '--header', 'Accept-Encoding: identity', '--header', 'Cache-Control: no-cache',
            '--write-out', '\n%{response_code}', _ORIGIN + path]
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C'}) as child:
            try:
                with DefaultSelector() as selector:
                    assert child.stdout is not None
                    fd = child.stdout.fileno()
                    selector.register(fd, EVENT_READ)
                    payload = bytearray()
                    limit = cap + len(_STATUS)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise ValueError('public desk request timed out')
                        chunk = os.read(fd, min(65536, limit + 1 - len(payload)))
                        if not chunk:
                            break
                        payload.extend(chunk)
                        if len(payload) > limit:
                            raise ValueError('public desk response exceeded byte limit')
                exit_code = child.wait(timeout=max(0, deadline - time.monotonic()))
                if time.monotonic() > deadline:
                    raise ValueError('public desk request timed out')
                if exit_code or not payload.endswith(_STATUS):
                    raise ValueError('public desk request did not return HTTP 200')
            finally:
                if child.poll() is None:
                    child.kill()
    except (OSError, subprocess.SubprocessError):
        raise ValueError('public desk request unavailable') from None
    return bytes(memoryview(payload)[:-len(_STATUS)])


def _preserve_board(root: Path, raw: bytes, digest: str) -> None:
    directory = root / 'desk-board'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Lock this directory so concurrent captures compress a particular digest just once.
        fcntl.flock(fd, fcntl.LOCK_EX)
        target = directory / f'{digest}.json.gz'
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError('invalid retained board archive path')
        if target.is_file():
            return
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                with gzip.GzipFile(fileobj=stream, mode='wb', filename='', mtime=0) as zipped:
                    zipped.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                os.replace(temporary, target)
                os.fsync(fd)
                parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        os.close(fd)


def capture_board(root: Path) -> dict:
    """Return board_sha256, observed_at, open_gaps, recorded, and inserted for this capture.

    Root is the frontier directory. The complete gzip is durable before the SQLite import.
    """
    raw = _get('/desk/board', _BOARD_TIME, _BOARD_BYTES)
    return archive.import_board_bytes(root, raw, limit=archive.MAX_ROWS,
                                      preserve=lambda digest: _preserve_board(root, raw, digest))


def _version(target: dict, event: str) -> dict:
    payload = json.dumps([event, target], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return {**target, 'version': sha256(payload.encode('utf-8')).hexdigest()}


def _settlement(document: dict, gap: str) -> str | None:
    checked = document.get('checked', [])
    withdrawn = document.get('withdrawn', {})
    if not isinstance(checked, list) or not isinstance(withdrawn, dict):
        raise ValueError('invalid public desk settlement evidence')
    if checked and (len(checked) != 1 or not isinstance(checked[0], dict)
                    or checked[0].get('id') != gap or checked[0].get('file') != proof_path(gap)):
        raise ValueError('ambiguous public desk checked evidence')
    if withdrawn and (withdrawn.keys() != {gap} or not isinstance(withdrawn[gap], str)
                      or not withdrawn[gap].strip()):
        raise ValueError('ambiguous public desk withdrawal evidence')
    if checked and withdrawn:
        raise ValueError('conflicting public desk settlement evidence')
    return 'checked' if checked else 'withdrawn' if withdrawn else None


def fetch_target(gap: str) -> dict | None:
    """Read the exact public check target (not a lease).

    Open: id, file, module, imports, statement, kind, level, observed_at, version,
    offerable, settled. Explicit terminal-only evidence: id, observed_at, version,
    settled. An absent row by itself cannot establish settlement.
    """
    if not valid_gap(gap):
        raise ValueError('expected an exact public desk gap')
    raw = _get(f'/desk/row?gap={gap}', _ROW_TIME, _ROW_BYTES)
    try:
        document = archive._strict_json(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    observed_at = archive._timestamp(document.get('updated_at'))
    rows = document.get('gaps')
    if observed_at is None or not isinstance(rows, list):
        return None
    settlement = _settlement(document, gap)
    if not rows:
        if settlement is None:
            return None
        return _version({'id': gap, 'observed_at': observed_at, 'settled': True}, settlement)
    if settlement is not None or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    offerable = row.get('offerable_now')
    if row.get('id') != gap or type(offerable) is not bool or row.get('kind', 'check') != 'check':
        return None
    try:
        target = project_target(row)
    except UnicodeError:
        return None
    if target is None:
        return None
    return _version({**target, 'observed_at': observed_at, 'offerable': offerable, 'settled': False}, 'open')
