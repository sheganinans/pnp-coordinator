"""Pack a completed Research export, or receive it over a scoped stdin command.

The receiver only persists an untrusted artifact; it has no desk or queue authority.
"""

import argparse
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time


SCHEMA = 'pnp-research-signal-v1'
COMMAND = 'pnp-research-receive-v1'
MAX_SOURCE = 512 * 1024
MAX_HEADER = 64 * 1024
MAX_MANIFEST = 64 * 1024 * 1024
MAX_RECEIPTS = 1024
READY_SCAN_SECONDS = 0.5
SHARD_FIELDS = ('shard', 'shards', 'shard_spec', 'search_assignment',
                'shard_id', 'shard_index', 'shard_count', 'shard_total')
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+', re.ASCII)
IMPORT = re.compile(r'(?:PEqualNP|Mathlib)(?:\.[A-Za-z0-9_]+)*', re.ASCII)
FIELDS = frozenset(('schema', 'id', 'unit', 'generation', 'source_pin', 'proof_pin', 'kind',
                    'path', 'module', 'posted_at', 'imports', 'statement_sha256',
                    'source_sha256', 'verdict', 'bytes'))


class Refused(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def object_pairs(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), 'duplicate JSON key')
    return data


def read_object(data):
    def nonfinite(_):
        raise Refused('nonfinite JSON number')

    row = json.loads(data, object_pairs_hook=object_pairs, parse_constant=nonfinite)
    require(isinstance(row, dict), 'expected JSON object')
    return row


def hex_id(value, size):
    return isinstance(value, str) and len(value) == size and all(c in '0123456789abcdef' for c in value)


def signal_id(row):
    # Renewed exact qualification at a new pin is distinct. Conflicting bytes
    # or target metadata at the same generation and pin are not a new signal.
    return sha256(canonical([SCHEMA, row['unit'], row['generation'], row['proof_pin']])).hexdigest()


def target_names(unit):
    require(isinstance(unit, str) and len(unit) <= 160 and GAP.fullmatch(unit), 'invalid target ID')
    stem = unit.replace('-', '_')
    return f'lean/PEqualNP/Outside/{stem}.lean', f'PEqualNP.Outside.{stem}'


def validate(row):
    require(row.keys() == FIELDS and row['schema'] == SCHEMA, 'unsupported signal schema')
    path, module = target_names(row['unit'])
    require(row['kind'] == 'prove' and (row['path'], row['module']) == (path, module),
            'unsupported or noncanonical target')
    generation = row['generation']
    require(isinstance(generation, str) and re.fullmatch(r'[0-9]{6}', generation) and generation != '000000',
            'invalid Research generation')
    require(all(hex_id(row[k], 40) for k in ('source_pin', 'proof_pin'))
            and all(hex_id(row[k], 64) for k in ('statement_sha256', 'source_sha256'))
            and row['id'] == signal_id(row), 'invalid signal or digest identity')
    posted, imports, verdict = row['posted_at'], row['imports'], row['verdict']
    require(isinstance(posted, str) and len(posted) <= 64 and datetime.fromisoformat(posted).tzinfo is not None,
            'invalid target posting time')
    require(isinstance(imports, list) and len(imports) <= 128
            and all(isinstance(x, str) and len(x) <= 256 and IMPORT.fullmatch(x) for x in imports),
            'invalid target imports')
    require(isinstance(verdict, str) and len(verdict) <= 4096 and verdict.isprintable()
            and verdict.startswith(f'ACCEPTED (check): {module}; axioms '), 'invalid Research verdict claim')
    require(type(row['bytes']) is int and 0 < row['bytes'] <= MAX_SOURCE, 'invalid source size')


def bounded_file(path, limit):
    # An approved local manifest path is never derived from network input.
    require(path == path.resolve(strict=True), 'redirected export file')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), 'expected regular export file')
        data = stream.read(limit + 1)
    require(len(data) <= limit, 'oversized export file')
    return data


def _sharded(row):
    return row.get('sharded', False) is not False or any(row.get(key) is not None for key in SHARD_FIELDS)


def pack(manifest, index, out):
    exported = read_object(bounded_file(manifest, MAX_MANIFEST))
    require(exported.get('schema') == 'pnp-dry-submission-v1' and exported.get('dry_run') is True
            and exported.get('submitted') is False and exported.get('board_error') is None
            and exported.get('local_pin') == exported.get('upstream_pin'), 'unqualified dry export')
    rows = exported.get('candidates')
    require(isinstance(rows, list) and 0 <= index < len(rows), 'unknown candidate index')
    candidate = rows[index]
    require(isinstance(candidate, dict) and candidate.get('status') == 'ready', 'candidate is not ready')
    unit = candidate.get('target_unit')
    path, module = target_names(unit)
    origin, target = candidate.get('source'), candidate.get('target')
    require(isinstance(origin, dict) and origin.get('unit') == unit and origin.get('kind') == 'exact_proof'
            and isinstance(target, dict) and target.get('id') == unit and target.get('kind') == 'prove'
            and target.get('checker_kind') == 'check' and target.get('twin_of') is None
            and not _sharded(target)
            and candidate.get('value') is None, 'unsupported Research provenance or target')
    require(all((row.get('path'), row.get('module')) == (path, module)
                for row in (candidate, {'path': target.get('file'), 'module': target.get('module')})),
            'export target is not canonical')
    statement = target.get('statement')
    # The exporter hashes the raw posted statement as UTF-8, not its Lean
    # rendering, a whitespace-normalized form, or the checked source.
    require(isinstance(statement, str) and bool(statement.strip()) and
            sha256(statement.encode('utf-8')).hexdigest() == candidate.get('statement_sha256'),
            'statement digest mismatch')
    artifact = Path('entries', unit, path)
    require(candidate.get('artifact') == artifact.as_posix(), 'invalid export artifact path')
    data = bounded_file(manifest.parent / artifact, MAX_SOURCE)
    row = dict(schema=SCHEMA, unit=unit, generation=origin.get('generation'), source_pin=origin.get('pin'),
               proof_pin=exported.get('upstream_pin'), kind='prove', path=path, module=module,
               posted_at=target.get('posted_at'), imports=target.get('imports'),
               statement_sha256=candidate.get('statement_sha256'), source_sha256=candidate.get('sha256'),
               verdict=candidate.get('verdict'), bytes=len(data))
    row['id'] = signal_id(row)
    validate(row)
    require(row['source_sha256'] == origin.get('sha256') == sha256(data).hexdigest(), 'source digest mismatch')
    out.write(canonical(row) + b'\n')
    out.write(data)


def _private_ledger(directory, *, create=False):
    require(directory == directory.resolve(strict=True), 'redirected receipt directory')
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mode = os.fstat(folder)
        require(mode.st_uid == os.geteuid() and not mode.st_mode & 0o077, 'receipt directory is not private')
        ledger = directory / 'received.sqlite3'
        for name in (ledger.name, ledger.name + '-journal', ledger.name + '-wal', ledger.name + '-shm'):
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                if create or name != ledger.name:
                    continue
                raise
            require(stat.S_ISREG(info.st_mode) and info.st_uid == mode.st_uid
                    and not info.st_mode & 0o077 and info.st_nlink == 1, 'unsafe receipt ledger')
        return folder, ledger
    except BaseException:
        os.close(folder)
        raise


def enabled(work):
    """Owner-controlled switch for future Research takes, not receipt custody."""
    try:
        folder, _ = _private_ledger((work / 'research-receipts').absolute())
        try:
            with os.fdopen(os.open('enabled', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   dir_fd=folder), 'rb') as stream:
                info = os.fstat(stream.fileno())
                expected = COMMAND.encode('ascii') + b'\n'
                return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                        and not info.st_mode & 0o077 and stream.read(len(expected) + 1) == expected)
        finally:
            os.close(folder)
    except (OSError, ValueError, RuntimeError):
        return False


def _read_ledger(work):
    folder, ledger = _private_ledger((work / 'research-receipts').absolute())
    try:
        return sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True, timeout=0.05)
    finally:
        os.close(folder)


def _stored(db, identity):
    # Return an invalid sentinel, distinct from no row, so a corrupt existing
    # receipt cannot redirect either a bounded read or an immutable retry.
    return db.execute("""SELECT
        CASE WHEN typeof(header)='blob' AND length(header) BETWEEN 1 AND ? THEN header END,
        CASE WHEN typeof(source)='blob' AND length(source) BETWEEN 1 AND ? THEN source END
        FROM received WHERE id=?""", (MAX_HEADER, MAX_SOURCE, identity)).fetchone()


def _load(db, identity):
    found = _stored(db, identity)
    if found is None or None in found:
        return None
    header, data = found
    try:
        row = read_object(header)
        validate(row)
        if (row['id'] == identity and canonical(row) == header and row['bytes'] == len(data)
                and row['source_sha256'] == sha256(data).hexdigest()):
            return row, data
    except (ValueError, OverflowError, RecursionError):
        pass
    return None


def artifact(work, signal_id):
    """Return exact durable bytes; neither receipt nor its verdict is authentication."""
    if hex_id(signal_id, 64):
        try:
            with closing(_read_ledger(work)) as db:
                return _load(db, signal_id)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            pass
    return None


def _local_git(base, *args, deadline=None):
    from _upstream_controls import _git

    timeout = 2 if deadline is None else deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError('local receipt scan deadline')
    return _git(base, *args, timeout=timeout)


def _pin_accepted(base, current, pin, *, deadline=None):

    if pin == current:
        return True
    # Resolve the exact commit, not a tag or a replace object.
    try:
        return (_local_git(base, 'rev-parse', '--verify', f'{pin}^{{commit}}',
                           deadline=deadline) == pin.encode('ascii') + b'\n'
                and not _local_git(base, 'merge-base', '--is-ancestor', pin, current, deadline=deadline))
    except (OSError, subprocess.SubprocessError):
        return False


def _unlanded(base, current, path, *, deadline=None):
    # A Git error cannot prove absence: ls-tree must succeed with an empty result.
    try:
        return not _local_git(base, 'ls-tree', '-z', '--full-tree', current, '--', path, deadline=deadline)
    except (OSError, subprocess.SubprocessError):
        return False


def eligible(work, row):
    """Check a validated artifact against the current local accepted ref."""
    from _upstream_controls import _base, accepted

    current = accepted(work)
    try:
        base = _base(work) if current is not None and not current.stopped else None
        pin, path = row['proof_pin'], row['path']
        return (base is not None and _pin_accepted(base, current.sha, pin)
                and _unlanded(base, current.sha, path)
                and (pin == current.sha or _unlanded(base, pin, path)))
    except (OSError, RuntimeError):
        return False


def ready(work, *, excluded):
    """Find the first eligible receipt without fetching or running Lean."""
    from _upstream_controls import _base, accepted

    skip = {item.replace('-', '_') for item in excluded}
    current = accepted(work)
    if current is None or current.stopped:
        return None
    try:
        base = _base(work)
    except (OSError, RuntimeError):
        return None
    deadline = time.monotonic() + READY_SCAN_SECONDS
    if base is None:
        return None
    pins, paths = {}, {}
    try:
        with closing(_read_ledger(work)) as db:
            # Close the row-ID cursor before Git work; otherwise its SQLite
            # read transaction would block concurrent detached receipts.
            identities = db.execute("SELECT CASE WHEN typeof(id)='text' AND length(id)=64 "
                                    'THEN id END FROM received ORDER BY rowid LIMIT ?',
                                    (MAX_RECEIPTS,)).fetchall()
            for identity, in identities:
                if time.monotonic() >= deadline:
                    return None
                if identity in skip or not hex_id(identity, 64):
                    continue
                found = _load(db, identity)
                if found is None:
                    continue
                row, _ = found
                pin, path = row['proof_pin'], row['path']
                if row['unit'].replace('-', '_') in skip:
                    continue
                if pin not in pins:
                    pins[pin] = _pin_accepted(base, current.sha, pin, deadline=deadline)
                if not pins[pin]:
                    continue
                for commit in (current.sha,) if pin == current.sha else (current.sha, pin):
                    key = (commit, path)
                    if key not in paths:
                        paths[key] = _unlanded(base, commit, path, deadline=deadline)
                    if not paths[key]:
                        break
                else:
                    return found
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        pass
    return None


def matches_grant(row, body):
    """Compare authoritative ordinary prove terms, not desk lease identity."""
    if not isinstance(body, dict) or not isinstance(body.get('gap'), dict):
        return False
    gap = body['gap']
    lease = body.get('lease')
    nested = (lease.get('terms'), lease.get('gap')) if isinstance(lease, dict) else ()
    if (any(_sharded(scope) for scope in (body, gap, lease, *nested) if isinstance(scope, dict))
            or gap.get('twin_of') is not None or gap.get('checker_kind', 'check') != 'check'
            or (gap.get('id'), gap.get('kind'), gap.get('file'), gap.get('module'),
                gap.get('posted_at'), gap.get('imports')) !=
               (row['unit'], 'prove', row['path'], row['module'], row['posted_at'], row['imports'])):
        return False
    statement = gap.get('statement')
    try:
        return isinstance(statement, str) and sha256(statement.encode('utf-8')).hexdigest() == row['statement_sha256']
    except UnicodeError:
        return False


def receive(directory, capacity, stream):
    header = stream.readline(MAX_HEADER + 1)
    require(len(header) <= MAX_HEADER and header.endswith(b'\n'), 'missing or oversized signal header')
    row = read_object(header)
    validate(row)
    data = stream.read(row['bytes'] + 1)
    require(len(data) == row['bytes'] and sha256(data).hexdigest() == row['source_sha256'],
            'source length or digest mismatch')
    header = canonical(row)
    require(len(header) <= MAX_HEADER, 'oversized canonical signal header')
    folder, ledger = _private_ledger(directory, create=True)
    try:
        # SQLite otherwise uses the caller's umask for a missing database.
        try:
            fd = os.open(ledger.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=folder)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(ledger, timeout=5)) as db, db:
            db.execute('PRAGMA synchronous=EXTRA')
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS received (id TEXT PRIMARY KEY, header BLOB NOT NULL, source BLOB NOT NULL)')
            prior = _stored(db, row['id'])
            if prior is None:
                count, used = db.execute('SELECT count(*), coalesce(sum(length(header)+length(source)),0) '
                                         'FROM received').fetchone()
                require(count < MAX_RECEIPTS and used + len(header) + len(data) <= capacity,
                        'private receipt quota exhausted')
                db.execute('INSERT INTO received VALUES (?,?,?)', (row['id'], header, data))
            else:
                require(prior == (header, data), 'immutable signal identity conflict')
        os.fsync(folder)
    finally:
        os.close(folder)
    return dict(state='received', id=row['id'], source_sha256=row['source_sha256'])


def timeout(_signum, _frame):
    raise Refused('signal input deadline expired')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    sender = commands.add_parser('pack')
    sender.add_argument('manifest', type=Path)
    sender.add_argument('index', type=int)
    receiver = commands.add_parser('receive')
    receiver.add_argument('directory', type=Path)
    receiver.add_argument('--capacity-bytes', type=int, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'pack':
            pack(args.manifest.absolute(), args.index, sys.stdout.buffer)
        else:
            # A protocol discriminator, not authentication. Only the external
            # restricted SSH forced-command configuration authenticates callers.
            require(os.environ.get('SSH_ORIGINAL_COMMAND') == COMMAND, 'unsupported original command')
            require(0 < args.capacity_bytes <= (1 << 40), 'invalid private receipt quota')
            os.umask(0o077)
            signal.signal(signal.SIGALRM, timeout)
            signal.alarm(30)
            result = receive(args.directory.absolute(), args.capacity_bytes, sys.stdin.buffer)
            signal.alarm(0)
            print(canonical(result).decode('ascii'), flush=True)
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError, OverflowError, RecursionError):
        print('invalid or unavailable Research artifact', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
