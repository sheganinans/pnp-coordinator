"""Bounded local Git reads from the retained proof-frontier archive."""
import os
from pathlib import Path
import re
import signal
import subprocess

OUTSIDE = 'lean/PEqualNP/Outside/'
PROOF_STEM = r'[a-z0-9]+(?:_[a-z0-9]+)*'
PROOF = re.compile(OUTSIDE + rf'(?:[LR]_{PROOF_STEM}|V_{PROOF_STEM}(?:__k[0-9]+)?)\.lean')
RESEARCH_NOTE = re.compile(r'notes/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.md')
SHA = re.compile(r'[0-9a-f]{40}')
REGULAR = (b'100644', b'100755')
BARE_CONFIG = re.compile(rb'\[core\]\n\trepositoryformatversion = 0\n\tfilemode = (?:true|false)\n\tbare = true\n')


class SourceError(RuntimeError):
    """Redacted archive read failure."""


def is_proof_path(path: str) -> bool:
    return len(path) <= len(OUTSIDE) + 167 and PROOF.fullmatch(path) is not None


def is_research_note(path: str) -> bool:
    """Validate the path of a retained public research note."""
    return RESEARCH_NOTE.fullmatch(path) is not None


def _env():
    return dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null',
                XDG_CONFIG_HOME='/dev/null', LC_ALL='C')


def _git(store: Path, *args: str, stdin: bytes = b'', timeout: int = 30) -> bytes:
    env = dict(_env(), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    command = ['git', '--git-dir', str(store), '--literal-pathspecs',
               '-c', 'core.hooksPath=/dev/null', '-c', 'credential.helper=', *args]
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


