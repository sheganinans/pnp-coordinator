"""Drop rebuildable accepted copies, never local files in a retired worker tree."""
from hashlib import file_digest
import os
import re


OUTSIDE = 'lean/PEqualNP/Outside'
PREFIX = OUTSIDE.encode() + b'/'
DIRECT_ENTRY = re.compile(rb'lean/PEqualNP/Outside/[A-Za-z0-9_.-]+')

MIN_DIRECTORY_BYTES = 256 * 1024

def _entries(status):
    return (entry[3:] for entry in status.split(b'\0') if entry)


def _evidence(tree, paths):
    result = {}
    for path in paths:
        f = tree / os.fsdecode(path)
        if f.is_symlink():
            result[path] = os.readlink(f)
        elif f.is_file():
            with f.open('rb') as source:
                result[path] = file_digest(source, 'sha256').digest()
    return result

def compact(tree, *, git, apply):
    outside = tree / OUTSIDE
    if (not outside.is_dir() or outside.resolve() != outside or outside.stat().st_size < MIN_DIRECTORY_BYTES):
        return False  # Only full, large materializations are worth rewriting.
    current = git(tree, 'config', '--worktree', '--bool', '--get', 'core.sparseCheckout')
    if current.returncode not in (0, 1) or current.stdout.strip() == b'true':
        return False
    status_args = ('status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all', '--ignored=matching')
    original = git(tree, *status_args)
    if original.returncode:
        return False
    paths = sorted({path for path in _entries(original.stdout) if path.startswith(PREFIX)})
    if any(not DIRECT_ENTRY.fullmatch(path) for path in paths):
        return False  # Preserve unusual or nested local entries instead of interpreting them as patterns.
    if not apply:
        return True
    evidence = _evidence(tree, paths)
    patterns = b'/*\n!/lean/PEqualNP/Outside/*\n' + b''.join(b'/' + path + b'\n' for path in paths)
    changed = git(tree, '-c', 'core.hooksPath=/dev/null', 'sparse-checkout', 'set', '--no-cone', '--stdin', data=patterns)
    if changed.returncode:
        raise OSError('retired worker sparse-checkout failed')
    verified = git(tree, *status_args)
    if verified.returncode or verified.stdout != original.stdout or _evidence(tree, paths) != evidence:
        raise OSError('retired worker sparse-checkout changed its local file snapshot')
    return True
