"""Stage the approved transient user units; never install or start them."""

import argparse
import os
from pathlib import Path
import re
import shutil
import stat


DESK = 'pnp-gleam-desk-owner.service'
WORKER = 'pnp-gleam-managed-candidate.service'
FEED = 'pnp-gleam-accepted-stop-feed.service'
TIMER = 'pnp-gleam-accepted-stop-feed.timer'
REPAIR = 'pnp-ec2-repair.service'
TARGET = 'pnp-gleam-production.target'

_TRANSIENT_HEADER = '# This is a transient unit file, created programmatically via the systemd API. Do not edit.'
_DATA = '/mnt/pnp-data'
_SCRATCH = f'{_DATA}/pnp-gleam-scratch'
_BIN = '/run/current-system/sw/bin'
_READY = '%t/pnp-gleam-accepted-stop-feed.ready'
_BROKER_HOST, _BROKER_PORT = '127.0.0.1', 14625

# Per-unit contracts, not a general systemd-to-systemd converter. New or missing
# properties require operator review rather than being silently dropped.
_FIELDS = {
    DESK: 'Type Restart RestartSec KillMode RuntimeDirectory RuntimeDirectoryMode WorkingDirectory Environment ExecStart',
    WORKER: 'Restart RestartSec UMask WorkingDirectory LoadCredential Environment ExecStart',
    FEED: 'UMask TimeoutStartSec Environment ExecStart',
    TIMER: 'OnActiveSec OnUnitActiveSec AccuracySec RemainAfterElapse',
    REPAIR: 'Type Restart RestartSec TimeoutStopSec KillMode WorkingDirectory Environment ExecStart',
}
_ENV = {
    DESK: frozenset(('PATH', 'ERL_FLAGS', 'GH_PROMPT_DISABLED')),
    WORKER: frozenset(('PATH', 'ERL_FLAGS', 'HOME', 'PNP_BWRAP', 'PNP_OMP_NODE_MODULES', 'OMP_AUTH_BROKER_URL')),
    FEED: frozenset(('PATH',)),
    REPAIR: frozenset(('PATH', 'OMP_PROFILE')),
}
_WORD = re.compile(r'''(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^ \t"'\\]+)(?=[ \t]|$)''')
_ESCAPE = re.compile(r'''\\[\\\"'nrt]''')
_PATH = re.compile(r'/[A-Za-z0-9._+@/-]+')
_SPAN = re.compile(r'[0-9]+(?:\.[0-9]+)?(?:us|ms|s|min|h|d|w)?(?: [0-9]+(?:\.[0-9]+)?(?:us|ms|s|min|h|d|w))*')
_MAX_FRAGMENT = 64 * 1024


class StageError(Exception):
    """A diagnostic safe to print without disclosing input text."""


def _words(value):
    """Accept whole-word systemd quotes; keep C escapes opaque for preservation."""
    words = []
    while value:
        match = _WORD.match(value)
        if not match:
            raise ValueError
        word = match[0]
        if word[0] in ("'", '"'):
            word = word[1:-1]
        if '\\' in _ESCAPE.sub('', word):
            raise ValueError
        words.append(word)
        value = value[match.end():].lstrip(' \t')
    return words


def _absolute(value):
    return bool(_PATH.fullmatch(value)) and not value.startswith('//') and os.path.normpath(value) == value


def _program(value, name):
    return _absolute(value) and value.rsplit('/', 1)[-1] == name


def _command(name, value):
    args = _words(value)
    if name == FEED:
        return (len(args) == 3 and _program(args[0], 'python3.12') and args[1] == '-B'
                and _program(args[2], 'refresh-stop.py'))
    if name == REPAIR:
        return len(args) == 4 and _program(args[0], 'python3') and args[1:] == ['-u', 'repair_inbox.py', 'watch']
    if name == DESK:
        return (len(args) == 8 and _program(args[0], 'bash') and args[1] == '-c' and bool(args[2])
                and args[3] == 'bash' and _program(args[4], 'proof-runtime') and args[5] == 'desk-owner'
                and _absolute(args[6]) and args[7] == 'serve')
    return (len(args) == 10 and _program(args[0], 'bash') and args[1] == '-c' and bool(args[2])
            and _program(args[4], 'proof-runtime') and args[5] == 'serve-managed' and _absolute(args[6])
            and args[7] == 'canary' and _absolute(args[8]) and _absolute(args[9]))


def _value(name, key, value):
    if key == 'ExecStart':
        return _command(name, value)
    if key == 'LoadCredential':
        words = _words(value)
        if len(words) != 1:
            return False
        credential_id, colon, path = words[0].partition(':')
        return (colon and credential_id == 'omp-broker' and _absolute(path)
                and not any(Path(path).is_relative_to(root) for root in ('/run', '/tmp', '/dev')))
    if key == 'WorkingDirectory':
        return value == str(Path.home() / 'src/pnp') if name == REPAIR else _absolute(value)
    if key.endswith('Sec'):
        return bool(_SPAN.fullmatch(value))
    if key in ('UMask', 'RuntimeDirectoryMode'):
        return bool(re.fullmatch(r'0?[0-7]{3}', value))
    if key == 'RuntimeDirectory':
        words = _words(value)
        return len(words) == 1 and bool(re.fullmatch(r'[A-Za-z0-9_-]+', words[0]))
    if key == 'Type':
        return value in ('exec', 'simple')
    if key == 'Restart':
        return value in ('on-failure', 'always')
    if key == 'KillMode':
        return value in ('control-group', 'mixed', 'process')
    if key == 'RemainAfterElapse':
        return value in ('no', 'yes')
    return True  # Nonempty, single-line Description.


def _fragment(name, text):
    if not text.startswith(_TRANSIENT_HEADER + '\n') or not text.endswith('\n'):
        raise StageError(f'{name}: not a complete transient fragment')
    section_name = 'Timer' if name == TIMER else 'Service'
    allowed = {'Unit': {'Description'}, section_name: set(_FIELDS[name].split())}
    fields = {'Unit': {}, section_name: {}}
    env_names = set()
    section = ''
    for number, raw in enumerate(text.split('\n'), 1):
        if re.search(r'[\x00-\x08\x0b-\x1f\x7f]', raw) or raw.rstrip(' \t').endswith('\\'):
            raise StageError(f'{name}:{number}: unsupported fragment syntax')
        line = raw.strip(' \t')
        if not line or line.startswith(('#', ';')):
            continue
        if line.startswith('[') and line.endswith(']') and line[1:-1] in allowed:
            section = line[1:-1]
            continue
        key, equals, value = line.partition('=')
        key, value = key.rstrip(' \t'), value.lstrip(' \t')
        if not equals or key not in allowed.get(section, ()):
            raise StageError(f'{name}:{number}: unexpected directive or section')
        values = fields[section].setdefault(key, [])
        try:
            if key == 'Environment':
                words = _words(value)
                if not words:
                    raise ValueError
                for word in words:
                    var, sep, setting = word.partition('=')
                    if not sep or var not in _ENV[name] or var in env_names:
                        raise ValueError
                    if var == 'OMP_AUTH_BROKER_URL' and setting != f'http://{_BROKER_HOST}:{_BROKER_PORT}':
                        raise ValueError
                    env_names.add(var)
            elif key == 'ExecStart' and not value:
                if values:
                    raise ValueError
            elif values and not (key == 'ExecStart' and values == ['']):
                raise ValueError
            elif not value or not _value(name, key, value):
                raise ValueError
        except ValueError:
            raise StageError(f'{name}:{number}: invalid {key} assignment') from None
        values.append(value)
    if any(fields[s].keys() != expected for s, expected in allowed.items()):
        raise StageError(f'{name}: missing required directive')
    if name != TIMER and (env_names != _ENV[name] or not fields['Service']['ExecStart'][-1]):
        raise StageError(f'{name}: missing required environment or executable')

    extras = {
        DESK: {'Unit': [f'After={FEED}'], 'Service': [
            f'ExecStartPre={_BIN}/mountpoint -q -- {_DATA}',
            f'ExecStartPre={_BIN}/test -f {_READY}',
        ]},
        WORKER: {'Service': [
            f'ExecStartPre={_BIN}/mountpoint -q -- {_DATA}',
            f'ExecStartPre={_BIN}/mountpoint -q -- {_SCRATCH}',
            f"ExecStartPre={_BIN}/bash -c 'exec 3<>/dev/tcp/{_BROKER_HOST}/{_BROKER_PORT}'",
        ]},
        FEED: {'Service': [
            'Type=oneshot',
            f'ExecStartPre={_BIN}/rm -f -- {_READY}',
            f'ExecStartPre={_BIN}/mountpoint -q -- {_DATA}',
            f'ExecStartPost={_BIN}/touch -- {_READY}',
        ]},
        TIMER: {'Timer': [f'Unit={FEED}']},
    }
    return '\n'.join(
        '\n'.join([f'[{s}]', *extras.get(name, {}).get(s, ()),
                   *(f'{key}={value}' for key, values in directives.items() for value in values), ''])
        for s, directives in fields.items()
    )


def _read_fragment(source, name):
    try:
        fd = os.open(source / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as fragment:
            info = os.fstat(fragment.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise StageError(f'{name}: fragment must be a user-owned regular file')
            raw = fragment.read(_MAX_FRAGMENT + 1)
        if len(raw) > _MAX_FRAGMENT:
            raise StageError(f'{name}: fragment is too large')
        return raw.decode('utf-8')
    except (OSError, UnicodeError):
        raise StageError(f'{name}: cannot read approved transient fragment') from None


def _private_destination(destination, runtime):
    try:
        parent = destination.parent.resolve(strict=True)
        info = destination.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError('staging destination must have an operator-owned private parent directory')
        if not destination.name or destination.name in ('.', '..'):
            raise StageError('staging destination must be a fresh directory')
        destination = parent / destination.name
        home = Path.home()
        protected = (Path(_DATA), runtime / 'systemd', home / '.config/systemd', home / '.local/share/systemd',
                     Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config') / 'systemd',
                     Path(os.environ.get('XDG_DATA_HOME') or home / '.local/share') / 'systemd')
        if any(destination.is_relative_to(root.resolve()) for root in protected):
            raise StageError('stage outside systemd unit paths and native data')
        return destination
    except (OSError, RuntimeError, ValueError):
        raise StageError('cannot inspect staging destination') from None


def _stage(destination):
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR', ''))
    if not runtime.is_absolute() or runtime == Path('/'):
        raise StageError('XDG_RUNTIME_DIR must name the user runtime directory')
    source = runtime / 'systemd' / 'transient'
    destination = _private_destination(destination, runtime)
    bundle = {name: _fragment(name, _read_fragment(source, name)) for name in _FIELDS}
    # Prefer an independent feed/timer and a restartable desk precheck to a
    # hard dependency that drops the desk start job when a cold refresh fails.
    # A desk retry must not re-pull the feed and increase its polling cadence.
    bundle[TARGET] = (
        '[Unit]\nDescription=PNP Gleam production\n'
        f'Wants={FEED} {TIMER} {DESK} {WORKER} {REPAIR}\n\n'
        '[Install]\nWantedBy=default.target\n'
    )
    try:
        destination.mkdir(mode=0o700)
    except OSError:
        raise StageError('cannot create fresh private staging destination') from None
    try:
        destination.chmod(0o700)
        for name, text in bundle.items():
            fd = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(text)
    except OSError:
        shutil.rmtree(destination, ignore_errors=True)
        raise StageError('cannot write private staging bundle') from None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='For offline verification: SYSTEMD_UNIT_PATH="$stage:" systemd-analyze --user verify "$stage"/*',
    )
    parser.add_argument('destination', type=Path, help='fresh directory under an operator-owned private parent')
    args = parser.parse_args(argv)
    try:
        _stage(args.destination)
    except StageError as e:
        parser.exit(1, f'gleam_boot: {e}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
