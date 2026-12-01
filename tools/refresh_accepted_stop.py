"""Publish the trusted accepted-main STOP projection for native intake."""

import argparse
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time


UPSTREAM = "https://github.com/open-goat/pequalnp-proofs.git"
UPSTREAM_REF = "refs/remotes/upstream/main"
FETCH_TIMEOUT = 15
SHA = re.compile(rb"[a-f0-9]{40}\n")
MAIN = re.compile(rb"([a-f0-9]{40})\trefs/heads/main\n")


@dataclass(frozen=True)
class Accepted:
    sha: str
    stopped: bool


def _git(base, *args, timeout):
    tool = shutil.which("git")
    if tool is None:
        raise OSError("Git unavailable")
    return subprocess.check_output(
        [tool, "-C", base, *args], stderr=subprocess.DEVNULL, timeout=timeout,
        env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
             "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
    )


def _remaining(deadline, limit=FETCH_TIMEOUT):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("accepted-main refresh deadline elapsed")
    return min(seconds, limit)


def _accepted(base, deadline):
    """Read the exact local accepted commit, or None if it cannot be checked."""
    try:
        raw = _git(base, "rev-parse", "--verify", f"{UPSTREAM_REF}^{{commit}}",
                   timeout=_remaining(deadline, 2))
        if SHA.fullmatch(raw):
            sha = raw[:-1].decode("ascii")
            # The literal root entry is the notice. Never read the worktree or its contents.
            tree = _git(base, "ls-tree", "-z", "--full-tree", sha, "--", "STOP",
                        timeout=_remaining(deadline, 2))
            return Accepted(sha, tree.endswith(b"\tSTOP\0"))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def _refresh(work):
    """Observe upstream without waiting for the existing proof fetch lock."""
    try:
        base = work / "proofs"
        git_dir = base / ".git"
        if not git_dir.is_dir() or git_dir.resolve() != git_dir:
            return None
        deadline = time.monotonic() + FETCH_TIMEOUT
        flags = os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
        with os.fdopen(os.open(work / "upstream-fetch.lock", flags, 0o600), "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            url = _git(base, "ls-remote", "--get-url", UPSTREAM, timeout=_remaining(deadline, 2))
            if url.strip() != UPSTREAM.encode("ascii"):
                return None
            transport = ("-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                         "-c", "http.followRedirects=false", "-c", "http.sslVerify=true",
                         "-c", "credential.helper=")
            local = _accepted(base, deadline)
            if local is not None:
                raw = _git(base, *transport, "ls-remote", "--exit-code", "--refs", UPSTREAM,
                           "refs/heads/main", timeout=_remaining(deadline))
                tip = MAIN.fullmatch(raw)
                if tip is None or tip[1] == b"0" * 40:
                    return None
                if tip[1] == local.sha.encode("ascii"):
                    return local
            _git(base, *transport, "fetch", "--no-write-fetch-head", "--no-tags",
                 "--no-recurse-submodules", "--no-auto-gc", UPSTREAM,
                 f"refs/heads/main:{UPSTREAM_REF}", timeout=_remaining(deadline))
            return _accepted(base, deadline)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _put(root, name, data):
    fd, temp = tempfile.mkstemp(dir=root, prefix=".fresh-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, root / name)
    finally:
        Path(temp).unlink(missing_ok=True)


def main(work, root):
    work = Path(work).absolute()
    root = Path(root)
    try:
        entry = root.lstat()
        valid = (root.is_absolute() and root.resolve() == root and stat.S_ISDIR(entry.st_mode)
                 and stat.S_IMODE(entry.st_mode) == 0o700 and entry.st_uid == os.geteuid())
    except (OSError, RuntimeError):
        valid = False
    if not valid:
        raise SystemExit("STOP feed requires an existing absolute real owner-private directory")

    accepted = _refresh(work)
    if accepted is None:
        raise SystemExit("accepted main not freshly confirmed; leaving STOP and freshness unchanged")
    if accepted.stopped:
        _put(root, "STOP", (accepted.sha + "\n").encode("ascii"))
    else:
        (root / "STOP").unlink(missing_ok=True)
    _put(root, "checked-at", b"")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    print(f"accepted={accepted.sha} STOP={'present' if accepted.stopped else 'absent'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", metavar="WORK", help="existing work root containing proofs/.git")
    parser.add_argument("root", metavar="ACCEPTED_DIR", help="existing absolute mode-0700 STOP feed directory")
    args = parser.parse_args()
    main(args.work, args.root)
