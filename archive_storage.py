"""Read-only mount identity checks and bounded, private storage history."""
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time


HISTORY_NAME = 'archive-storage.jsonl'
_HISTORY_TMP = '.archive-storage.jsonl.tmp'
_HISTORY_AGE = 30 * 24 * 3600
_HISTORY_ROWS = 4096
_HISTORY_BYTES = 8 * 1024 * 1024
_EXTRA_LIMIT = 32
_QUERY_TIMEOUT = 5
_QUERY_BYTES = 64 * 1024
_UUID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', re.ASCII)
_DEV = re.compile(r'[0-9]{1,10}:[0-9]{1,10}', re.ASCII)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_COUNTERS = ('bytes_total', 'bytes_free', 'bytes_available',
             'inodes_total', 'inodes_free', 'inodes_available')


@dataclass(frozen=True)
class Mount:
    path: Path
    uuid: str
    device: int
    mount_id: int


def _absolute(path):
    if path.anchor != '/' or '..' in path.parts or len(os.fsencode(path)) >= 4096:
        raise ValueError(f'not a canonical absolute path: {path}')
    return path


@contextmanager
def _directory(path):
    """Open every component without following links, including ancestors."""
    _absolute(path)
    fd = os.open('/', _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _findmnt_output(path, option):
    command = ['findmnt', '--kernel=mountinfo', '--all',
               '--json', '--list', '--output', 'TARGET,UUID,MAJ:MIN,ID', option, str(path)]
    deadline = time.monotonic() + _QUERY_TIMEOUT
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={**os.environ, 'LC_ALL': 'C'}) as proc:
        output = bytearray()
        try:
            assert proc.stdout is not None
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not sel.select(remaining):
                        raise TimeoutError(f'findmnt timed out: {path}')
                    chunk = os.read(proc.stdout.fileno(), min(8192, _QUERY_BYTES + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > _QUERY_BYTES:
                        raise ValueError(f'findmnt output exceeded limit: {path}')
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError(f'findmnt could not resolve mount: {path}')
        finally:
            if proc.returncode is None:
                proc.kill()
    return output


def _uuid(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _mount_for(path, *, exact):
    _absolute(path)
    result = json.loads(_findmnt_output(path, '--mountpoint' if exact else '--target'))
    rows = result.get('filesystems') if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError(f'absent or ambiguous mount: {path}')
    row = rows[0]
    target, uuid, majmin, mount_id = (row.get(key) for key in ('target', 'uuid', 'maj:min', 'id'))
    if (not isinstance(target, str) or not isinstance(uuid, str) or not _uuid(uuid) or not isinstance(majmin, str)
            or not _DEV.fullmatch(majmin) or type(mount_id) is not int or mount_id <= 0):
        raise ValueError(f'incomplete mount identity: {path}')
    root = _absolute(Path(target))
    if str(root) != target or (root != path if exact else not path.is_relative_to(root)):
        raise ValueError(f'mount target disagrees with requested path: {path}')
    try:
        device = os.makedev(*map(int, majmin.split(':')))
    except OverflowError as exc:
        raise ValueError(f'invalid mount device number: {path}') from exc
    return Mount(root, uuid, device, mount_id)


def _require_fd(fd, mount):
    with open(f'/proc/self/fdinfo/{fd}', 'rb') as info:
        data = info.read(4097)
    ids = re.findall(rb'^mnt_id:\s*([0-9]+)$', data, re.MULTILINE)
    if (len(data) > 4096 or len(ids) != 1 or int(ids[0]) != mount.mount_id
            or os.fstat(fd).st_dev != mount.device):
        raise ValueError(f'opened directory disagrees with mount metadata: {mount.path}')


@contextmanager
def _bound(mount):
    with _directory(mount.path) as fd:
        if _mount_for(mount.path, exact=True) != mount:
            raise ValueError(f'mount identity changed: {mount.path}')
        _require_fd(fd, mount)
        yield fd


def archive_mount(path: Path, expected_uuid: str) -> Mount:
    """Require the configured UUID on an exact non-root mount, not its parent FS."""
    if path == Path('/') or not _uuid(expected_uuid):
        raise ValueError('archive requires a non-root mountpoint and an explicit filesystem UUID')
    with _directory(path) as fd:
        mount = _mount_for(path, exact=True)
        if mount.uuid != expected_uuid:
            raise ValueError(f'archive UUID disagrees with configuration: {path}')
        _require_fd(fd, mount)
        return mount


def require_current(mount: Mount) -> None:
    with _bound(mount):
        pass


def available_bytes(mount: Mount) -> int:
    with _bound(mount) as fd:
        stats = os.fstatvfs(fd)
        return stats.f_bavail * stats.f_frsize


def _sample(fd, mount, now):
    stats = os.fstatvfs(fd)
    counters = (stats.f_blocks * stats.f_frsize, stats.f_bfree * stats.f_frsize,
                stats.f_bavail * stats.f_frsize, stats.f_files, stats.f_ffree, stats.f_favail)
    return {'timestamp': now, 'uuid': mount.uuid, 'mountpoint': str(mount.path),
            **dict(zip(_COUNTERS, counters))}


def _private_file(fd):
    meta = os.fstat(fd)
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
            or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_nlink != 1):
        raise ValueError('storage history is not an owner-private regular file')


def _timestamp(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _encode(row):
    return json.dumps(row, allow_nan=False, separators=(',', ':')).encode('ascii') + b'\n'


def _history(dirfd):
    try:
        fd = os.open(HISTORY_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, 'rb') as history:
        _private_file(history.fileno())
        data = history.read(_HISTORY_BYTES + 1)
    if (len(data) > _HISTORY_BYTES or data.count(b'\n') > _HISTORY_ROWS
            or (data and not data.endswith(b'\n'))):
        raise ValueError('storage history exceeds bounds or is incomplete')
    rows = []
    for line in data.split(b'\n')[:-1]:
        row = json.loads(line)
        if (not isinstance(row, dict) or row.keys() != {'timestamp', 'uuid', 'mountpoint', *_COUNTERS}
                or not _timestamp(row['timestamp']) or not _uuid(row['uuid'])
                or not isinstance(row['mountpoint'], str)
                or str(_absolute(Path(row['mountpoint']))) != row['mountpoint']
                or any(type(row[key]) is not int or row[key] < 0 for key in _COUNTERS)):
            raise ValueError('invalid storage history record')
        rows.append(row)
    return rows


def _write_history(dirfd, rows, now):
    rows = [row for row in rows if row['timestamp'] >= now - _HISTORY_AGE]
    rows.sort(key=lambda row: row['timestamp'])
    kept = []
    size = 0
    for row in reversed(rows[-_HISTORY_ROWS:]):
        line = _encode(row)
        if size + len(line) > _HISTORY_BYTES:
            break
        kept.append(line)
        size += len(line)
    # Recover an interrupted atomic write only if its temporary file is private.
    try:
        stale = os.open(_HISTORY_TMP, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    except FileNotFoundError:
        pass
    else:
        try:
            _private_file(stale)
            os.unlink(_HISTORY_TMP, dir_fd=dirfd)
        finally:
            os.close(stale)
    fd = os.open(_HISTORY_TMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dirfd)
    published = False
    try:
        with os.fdopen(fd, 'wb') as history:
            os.fchmod(history.fileno(), 0o600)
            history.writelines(reversed(kept))
            history.flush()
            os.fsync(history.fileno())
        os.replace(_HISTORY_TMP, HISTORY_NAME, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        published = True
        os.fsync(dirfd)
    finally:
        if not published:
            os.unlink(_HISTORY_TMP, dir_fd=dirfd)


def record_storage(work: Path, archive: Mount | None, *, now: float,
                   extra_mounts: Iterable[Path] = (), root_uuid: str | None = None) -> None:
    """Sample attested mounts; root-only telemetry never relaxes archive placement."""
    if (archive is None and (not isinstance(root_uuid, str) or not _uuid(root_uuid))) or (
            archive is not None and root_uuid is not None):
        raise ValueError('root-only storage history requires an explicit root UUID without an archive')
    if not _timestamp(now):
        raise ValueError('storage sample requires a finite nonnegative timestamp')
    with _directory(work) as work_fd:
        meta = os.fstat(work_fd)
        if meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
            raise ValueError('storage history requires an owner-controlled work directory')
        fcntl.flock(work_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        source = _mount_for(work, exact=False)
        _require_fd(work_fd, source)
        if archive is None:
            if source.path != Path('/') or source.uuid != root_uuid:
                raise ValueError('root-only storage UUID disagrees with the work filesystem')
        elif source.device == archive.device or source.uuid == archive.uuid:
            raise ValueError('archive must be a separate filesystem from work')
        with _bound(source):
            samples = [_sample(work_fd, source, now)]
        seen = {source.path: source}
        uuid_devices = {source.uuid: source.device}

        def add(mount):
            prior = seen.get(mount.path)
            if prior is not None and prior != mount:
                raise ValueError(f'ambiguous mount identity: {mount.path}')
            if uuid_devices.setdefault(mount.uuid, mount.device) != mount.device:
                raise ValueError(f'filesystem UUID is ambiguous: {mount.uuid}')
            with _bound(mount) as fd:
                if prior is None:
                    samples.append(_sample(fd, mount, now))
            seen[mount.path] = mount

        if archive is not None:
            add(archive)
        for index, path in enumerate(extra_mounts):
            if index >= _EXTRA_LIMIT:
                raise ValueError('too many extra mounts for storage sampling')
            add(_mount_for(path, exact=True))
        _write_history(work_fd, _history(work_fd) + samples, now)
