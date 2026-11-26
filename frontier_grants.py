"""Optional posted-target context for Sol; never a lease or eligibility record."""
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

from brief import UUID

GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
PIN = re.compile(r'[0-9a-f]{40}')
MODULE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
MAX_BYTES = 8192
LEVELS = ('warmup', 'solid', 'hard', 'open')


def valid_gap(gap):
    return isinstance(gap, str) and len(gap) <= 160 and GAP.fullmatch(gap) is not None


def project_target(posted, *, secret=''):
    """Project exact posted contents without asserting preparation or a proof pin."""
    gap = posted.get('id')
    if not valid_gap(gap):
        return None
    stem = gap.replace('-', '_')
    path = f'lean/PEqualNP/Outside/{stem}.lean'
    module = f'PEqualNP.Outside.{stem}'
    statement = posted.get('statement')
    imports = posted.get('imports')
    mode = posted.get('kind', 'check')
    if (posted.get('file') != path or posted.get('module') != module
            or mode not in ('check', 'refute')
            or not isinstance(statement, str) or not statement.strip() or len(statement.encode()) > 6000
            or '--' in statement or '/-' in statement or CONTROL.search(statement) or UUID.search(statement)
            or (secret and secret in statement) or not isinstance(imports, list) or len(imports) > 64
            or any(not isinstance(i, str) or len(i) > 128 or not MODULE.fullmatch(i)
                   or (secret and secret in i) for i in imports)):
        return None
    level = posted.get('level')
    return {'id': gap, 'statement': statement, 'kind': mode, 'module': module, 'file': path,
            'imports': imports, 'level': level if level in LEVELS else None}


def project(posted, pin, when, *, secret=''):
    if (not isinstance(pin, str) or not PIN.fullmatch(pin) or pin == '0' * 40
            or type(when) is not int or when <= 0):
        return None
    target = project_target(posted, secret=secret)
    if target is None:
        return None
    return {**target, 'proof_pin': pin, 'prepared_at': when, 'source': 'prepared-posted-target-not-lease-status'}


def publish(root: Path, posted, pin, secret):
    """Write only into an enabled frontier; omit unsafe or oversized optional context."""
    if not (root / 'frontier.sqlite3').is_file():
        return False
    context = project(posted, pin, int(time.time()), secret=secret)
    if context is None:
        return False
    payload = json.dumps(context, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(payload) > MAX_BYTES or (secret and secret.encode() in payload):
        return False
    directory = root / 'grants'
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise OSError('redirected grant context directory')
    # Publish complete bytes at once; the worker never consults an open receipt.
    with NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            os.replace(temporary, directory / (context['id'] + '.json'))
        finally:
            temporary.unlink(missing_ok=True)
    return True


def lookup(root: Path, gap):
    """Read one exact target's prepared context, not all known assignments."""
    if not valid_gap(gap):
        raise ValueError('expected one canonical grant ID')
    directory = root / 'grants'
    path = directory / (gap + '.json')
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    with path.open('rb') as stream:
        payload = stream.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        return None
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get('id') != gap:
        return None
    return project(data, data.get('proof_pin'), data.get('prepared_at'))
