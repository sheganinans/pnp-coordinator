"""Read one local frontier page without blocking on collection or analysis."""
from contextlib import suppress
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import signal
import sqlite3
import subprocess
import sys
from threading import Thread
from time import monotonic


_VIEWS = ('core', 'notes', 'catalog', 'history', 'commits', 'structure', 'research', 'hub')
_WALL_SECONDS = 1.5
_MAX_BYTES = 16 * 1024
_WORKER = Path(__file__).resolve()


def _unavailable(reason: str, error: str) -> dict:
    return {'state': 'unavailable', 'reason': reason, 'error': error}


def _child_page(root: str, view: str, key: str, cursor: str, pin: str) -> bytes:
    # Import the backend only in the time-bounded child.
    from frontier import encode, lookup

    try:
        if view == 'prepared-grant':
            from desk_opportunity_store import history as desk_history
            from frontier_grants import lookup as lookup_grant
            local = Path(root).absolute()
            grant = lookup_grant(local, key)
            observations = desk_history(local, key, limit=3)
            page = {'grant': grant, 'desk_observations': observations} if grant or observations else (
                _unavailable('source', 'no prepared grant context or archived desk observations'))
            payload = encode(page).encode('ascii')
            if len(payload) <= _MAX_BYTES:
                return payload
            return encode(_unavailable('oversize', 'prepared grant exceeds the local page cap')).encode('ascii')
        for limit in (8, 4, 2, 1):
            page = lookup(Path(root).absolute(), view, key, cursor, pin, limit)
            if 'state' in page:
                page = _unavailable('source', f'local frontier: {page["state"]}')
            payload = encode(page).encode('ascii')
            if len(payload) <= _MAX_BYTES:
                return payload
            # A watch update must not move the accepted pin during size reduction.
            pin = page.get('pin', pin)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return encode(_unavailable('invalid_or_unavailable',
                                   'invalid selector or unavailable local frontier evidence')).encode('ascii')
    return encode(_unavailable('oversize', 'one frontier result exceeds the 16 KiB page limit')).encode('ascii')


def _receive(fd: int, deadline: float) -> bytearray:
    payload = bytearray()
    with DefaultSelector() as selector:
        selector.register(fd, EVENT_READ)
        while len(payload) <= _MAX_BYTES:
            remaining = deadline - monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(fd, _MAX_BYTES + 1 - len(payload))
            if not chunk:
                return payload
            payload.extend(chunk)
    raise ValueError('oversized frontier response')


def _stop(proc: subprocess.Popen, deadline: float) -> None:
    # The worker starts its own session, and catalog Git inherits that process group.
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=max(0, deadline - monotonic()))
    except subprocess.TimeoutExpired:
        # Reap even if the child has not exited by the time the caller must proceed.
        Thread(target=proc.wait, daemon=True).start()


def read_page(root: Path | str, view: str, key: str, cursor: str = '', pin: str = '') -> dict:
    """Replay an allowlisted lookup under one 1.5-second budget and a 16 KiB JSON cap."""
    if view not in _VIEWS:
        return _unavailable('invalid', 'invalid frontier view')
    return _read(root, view, key, cursor, pin)


def read_grant(root: Path | str, gap: str) -> dict:
    """Read a Sol-only, exact target projection under the existing local deadline."""
    return _read(root, 'prepared-grant', gap, '', '')


def _read(root, view, key, cursor, pin):
    deadline = monotonic() + _WALL_SECONDS
    if any(not isinstance(value, str) or len(value) > bound or '\0' in value
           for value, bound in ((key, 240), (cursor, 240), (pin, 40))):
        return _unavailable('invalid', 'invalid local frontier selector')

    try:
        proc = subprocess.Popen(
            [sys.executable, '-S', '-B', _WORKER, root, view, key, cursor, pin],
            env={'PATH': os.environ.get('PATH', os.defpath)}, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except (TypeError, ValueError):
        return _unavailable('invalid', 'invalid local frontier root')
    except OSError:
        return _unavailable('source', 'could not start local frontier lookup')

    stream = proc.stdout
    assert stream is not None
    try:
        with stream:
            payload = _receive(stream.fileno(), deadline)
        if proc.wait(timeout=max(0, deadline - monotonic())):
            return _unavailable('source', 'local frontier lookup failed')
        page = json.loads(payload)
        if monotonic() >= deadline:
            raise TimeoutError
        if isinstance(page, dict):
            return page
    except (TimeoutError, subprocess.TimeoutExpired):
        return _unavailable('timeout', 'local frontier lookup exceeded 1.5 seconds')
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if proc.returncode is None:
            _stop(proc, deadline)
    return _unavailable('source', 'invalid local frontier response')


if __name__ == '__main__':
    sys.stdout.buffer.write(_child_page(*sys.argv[1:]))
