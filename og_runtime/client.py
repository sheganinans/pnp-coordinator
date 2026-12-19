"""Process boundary for a generation's pinned official og zipapp."""

from __future__ import annotations

import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import BinaryIO, Sequence

_HUB = "pnp"
_GLOBAL_FLAGS = frozenset({"--agent", "--hub", "--cause", "--json"})
_AGENT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
_ID = re.compile(r"[a-f0-9]{64}")
_JSON_LIMIT = 16 * 1024 * 1024
_POLL_SECONDS = 0.1
_RETAINED_LEASE = frozenset({"files-pending", "draft-not-writable"})
# og 2.3.32's sandbox._watched/_wait may spend 2s joining a reader,
# 2s waiting for its runtime client and 60s on named-container removal.
_INTERRUPT_GRACE = 65.0
_KILL_REAP_GRACE = 1.0


@dataclass(frozen=True, slots=True)
class OgResult:
    returncode: int | None
    payload: dict | None
    stdout_path: Path
    stderr_path: Path
    stdout_preview: str
    stderr_preview: str
    failure: str | None
    mutation_possible: bool
    uncertain: bool


def _board_wait(args: tuple[str, ...]) -> bool:
    """Only the board form can acquire; don't mistake an option value for a task."""
    rest = iter(args[1:])
    for arg in rest:
        if arg in {"--timeout", "--kind"}:
            next(rest, None)
        elif arg == "--verdict" or re.fullmatch(r"[a-f0-9]{8,64}", arg):
            return False
    return True


def _mutation_possible(args: tuple[str, ...]) -> bool:
    # This classifies upstream work mutations, not local og news/cache writes.
    if args[0] == "wait":
        return _board_wait(args)
    return args[0] not in {"status", "version", "--version"}


def _split_add(args: Sequence[str]) -> bool:
    return len(args) == 4 and args[0] == "add" and args[2] == "--split"


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _preview(stream: BinaryIO, limit: int) -> str:
    size = os.fstat(stream.fileno()).st_size
    stream.seek(0)
    if size <= limit:
        return stream.read(limit).decode("utf-8", "replace")
    head = (limit + 1) // 2
    tail = limit // 2
    first = stream.read(head).decode("utf-8", "replace")
    stream.seek(-tail, os.SEEK_END)
    last = stream.read(tail).decode("utf-8", "replace")
    return f"{first}\n[... {size - limit} bytes omitted ...]\n{last}"


def _non_json_constant(value: str) -> None:
    raise ValueError(f"not a JSON constant: {value}")


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _landed(payload: dict) -> bool:
    lease = payload.get("lease")
    return (payload.get("cause") == _HUB and _is_id(payload.get("task"))
            and isinstance(lease, dict) and type(lease.get("until")) is int
            and isinstance(payload.get("pack"), dict) and isinstance(payload.get("file"), str)
            and isinstance(payload.get("closure_dir"), str))


def _split_ack(payload: dict, task: str) -> bool:
    receipt = payload.get("receipt")
    return (payload.get("verb") == "add" and payload.get("ok") is True
            and payload.get("cause") == _HUB and payload.get("task") == task
            and isinstance(receipt, dict) and receipt.get("kind") == "split"
            and receipt.get("task", task) == task
            and _is_id(receipt.get("id")) and _is_id(receipt.get("bytes")))


def _success_shape(payload: dict, args: tuple[str, ...]) -> bool:
    verb = args[0]
    if verb == "status":
        if "--handins" in args:
            return isinstance(payload.get("hand_ins"), list)
        return (isinstance(payload.get("takes"), list) and isinstance(payload.get("recent"), list)
                and (payload.get("account") is None or isinstance(payload.get("account"), dict)))
    if verb == "take":
        return _landed(payload)
    if verb == "next" or (verb == "wait" and _board_wait(args)):
        if payload.get("cause") != _HUB:
            return False
        look = payload.get("leased") is False and isinstance(payload.get("look"), list)
        if verb == "next":
            return (_landed(payload) or look or isinstance(payload.get("review"), str)
                    or (payload.get("nothing") is True and isinstance(payload.get("verified"), list)))
        woke = payload.get("woke")
        return ((woke == "task" and (_landed(payload) or look))
                or (woke == "doctrine" and isinstance(payload.get("doctrine_version"), str))
                or (woke == "verdict" and isinstance(payload.get("hand_ins"), list)))
    receipt = payload.get("receipt")
    if verb == "check":
        return payload.get("verdict") == "pass" and isinstance(receipt, dict) and bool(receipt)
    if verb == "submit":
        return _is_id(payload.get("task")) and isinstance(receipt, dict) and _is_id(receipt.get("id"))
    if _split_add(args):
        return _split_ack(payload, args[1])
    if verb == "drop":
        return _is_id(payload.get("task")) and _is_id(payload.get("event"))
    if verb == "renew":
        lease = payload.get("lease")
        return _is_id(payload.get("task")) and isinstance(lease, dict) and type(lease.get("until")) is int
    return True


def _read_payload(stream: BinaryIO, returncode: int, args: tuple[str, ...]) -> tuple[dict | None, str | None]:
    if os.fstat(stream.fileno()).st_size > _JSON_LIMIT:
        return None, "output-too-large"
    stream.seek(0)
    try:
        payload = json.loads(stream.read(_JSON_LIMIT + 1).decode("utf-8"), parse_constant=_non_json_constant)
    except (ValueError, RecursionError):
        return None, "invalid-output"
    if not isinstance(payload, dict):
        return None, "invalid-output"
    expected = "version" if args[0] == "--version" else args[0]
    if payload.get("verb") != expected:
        return None, "invalid-output"
    if returncode == 0:
        if payload.get("ok") is not True or not _success_shape(payload, args):
            return None, "invalid-output"
    elif (payload.get("ok") is not False or type(payload.get("exit")) is not int
          or payload["exit"] != returncode or not isinstance(payload.get("refused"), str)):
        return None, "invalid-output"
    elif payload["refused"] in _RETAINED_LEASE:
        if not _is_id(payload.get("task")) or type(payload.get("until")) is not int:
            return None, "invalid-output"
        return payload, "mutation-retained"
    return payload, None


def _stop(proc: subprocess.Popen) -> bool:
    """Let official Python unwind; then kill remaining original-group processes."""
    if proc.returncode is not None:
        return True  # already reaped; don't signal a potentially recycled id
    try:
        os.kill(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + _INTERRUPT_GRACE
    # Observe exit without reaping: keep the original group id reserved while
    # we give the client's finally blocks time to run, then kill any helpers.
    while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, _POLL_SECONDS))
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=_KILL_REAP_GRACE)
    except subprocess.TimeoutExpired:
        return False
    return True


def _wait(proc: subprocess.Popen, deadline: float, cancel: Event | None) -> str | None:
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            return "cancelled"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        try:
            proc.wait(timeout=remaining if cancel is None else min(remaining, _POLL_SECONDS))
        except subprocess.TimeoutExpired:
            continue
    return "killed" if proc.returncode < 0 else None


class OgClient:
    """Invoke an already verified zipapp by its generation's immutable local path.

    An invocation never retries. After an uncertain work mutation, reconcile with
    official status before deciding what (if anything) to invoke next.
    """

    def __init__(self, pyz: str | Path, og_home: str | Path, raw_dir: str | Path, *,
                 python: str | Path = sys.executable, preview_bytes: int = 4096) -> None:
        if preview_bytes < 2:
            raise ValueError("preview_bytes must be at least two")
        self.pyz = Path(pyz).resolve()
        self.og_home = Path(og_home).resolve()
        self.raw_dir = Path(raw_dir).resolve()
        self.python = os.fspath(python)
        self.preview_bytes = preview_bytes

    def run(self, agent: str, args: Sequence[str], *, timeout: float,
            cancel: Event | None = None, cwd: str | Path | None = None) -> OgResult:
        if not _AGENT.fullmatch(agent):
            raise ValueError("an official named agent is required")
        if isinstance(args, str):
            raise TypeError("args must be a sequence of argument strings")
        args = tuple(args)
        if not args or any(arg in _GLOBAL_FLAGS for arg in args):
            raise ValueError("supply an og command without global flags")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number of seconds")
        mutation_possible = _mutation_possible(args)
        argv = [self.python, "-I", os.fspath(self.pyz), "--agent", agent, "--hub", _HUB, "--json", *args]
        env = {**os.environ, "OG_HOME": os.fspath(self.og_home), "OG_AUTO_UPDATE": "0"}
        env.pop("OG_AGENT", None)
        self.raw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="og-", dir=self.raw_dir))
        stdout_path, stderr_path = run_dir / "stdout.raw", run_dir / "stderr.raw"
        proc = None
        payload, failure = None, None
        with (stdout_path.open("x+b") as stdout, stderr_path.open("x+b") as stderr):
            os.fchmod(stdout.fileno(), 0o600)
            os.fchmod(stderr.fileno(), 0o600)
            _sync_dir(run_dir)
            _sync_dir(self.raw_dir)
            if cancel is not None and cancel.is_set():
                failure = "cancelled"
            else:
                deadline = time.monotonic() + timeout
                try:
                    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                            stdout=stdout, stderr=stderr, start_new_session=True)
                except OSError as exc:
                    stderr.write(f"og launch failed: {exc}\n".encode("utf-8", "backslashreplace"))
                    failure = "launch-failed"
                else:
                    try:
                        failure = _wait(proc, deadline, cancel)
                    except BaseException:
                        _stop(proc)
                        raise
                    else:
                        if failure in {"cancelled", "timeout"}:
                            reaped = _stop(proc)
                            stderr.seek(0, os.SEEK_END)
                            detail = (
                                f"\nog {failure}: SIGINT to client; up to {_INTERRUPT_GRACE:g}s for "
                                f"official cleanup, then SIGKILL to original process group and "
                                f"up to {_KILL_REAP_GRACE:g}s to reap client; "
                                f"client {'reaped' if reaped else 'not reaped'}. "
                                "Checker containers and detached runtime processes are not verified stopped.\n"
                            )
                            stderr.write(detail.encode("utf-8"))
                            stderr.flush()
                    finally:
                        os.fsync(stdout.fileno())
                        os.fsync(stderr.fileno())
            if proc is None:
                stderr.flush()
                os.fsync(stdout.fileno())
                os.fsync(stderr.fileno())
            returncode = proc.returncode if proc is not None else None
            if failure is None and returncode is not None:
                payload, failure = _read_payload(stdout, returncode, args)
            stdout_preview = _preview(stdout, self.preview_bytes)
            stderr_preview = _preview(stderr, self.preview_bytes)
        # A structured upstream refusal can itself report a retained lease. Keep
        # its payload intact; transport/internal errors cannot exclude a mutation.
        uncertain_refusal = payload is not None and payload.get("refused") in {
            "door-unreachable", "door-garbled", "og-failed",
        }
        uncertain = failure == "mutation-retained" or (
            mutation_possible and proc is not None and (failure is not None or uncertain_refusal)
        )
        return OgResult(returncode, payload, stdout_path, stderr_path, stdout_preview, stderr_preview,
                        failure, mutation_possible, uncertain)
