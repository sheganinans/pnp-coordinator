#!/usr/bin/env python3
"""One-shot fallback for the Ops Main's broad journal receiver."""

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile


UNITS = (
    "pnp-ec2-desk.service",
    "pnp-ec2-dispatch.service",
    "pnp-ec2-lifecycle.service",
    "pnp-ec2-github-alerts.service",
    "pnp-ec2-policy.service",
    "pnp-ec2-repair.service",
    "pnp-ec2-prune.service",
    "pnp-ec2-workspace-archive.service",
)
PATTERNS = Path(__file__).with_name("ops-journal-alerts.ere")
PAGE = 16
IO_TIMEOUT = 15
FOOTER = b"-- cursor: "


class Refused(Exception):
    pass


@contextmanager
def exclusive(state):
    fd = os.open(state.with_suffix(state.suffix + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("state already has an active waiter or update") from None
        yield
    finally:
        os.close(fd)


def read_state(path):
    with path.open() as file:
        state = json.load(file)
    if state["version"] != 1:
        raise Refused("unsupported state version")
    return state


def persist(path, state):
    # Cursor and pending page are always replaced together, before stdout.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def cursor(line):
    value = json.loads(line)["__CURSOR"]
    if not isinstance(value, str) or not value or not value.isascii() or not value.isprintable():
        raise Refused("invalid journal cursor")
    return value


def run(argv, **kwargs):
    return subprocess.run(argv, stdout=subprocess.PIPE, timeout=IO_TIMEOUT, **kwargs)


def journal_output(argv):
    result = run(argv)
    if result.returncode:
        raise Refused(f"journalctl failed (exit {result.returncode})")
    return result.stdout


def page_cursors(journal, start, prior):
    raw = journal_output([*journal, start, "--output=json", "--output-fields=_BOOT_ID",
                          f"--lines=+{PAGE + bool(prior)}"])
    ids = [cursor(line) for line in raw.splitlines()]
    if prior:
        if not ids or ids[0] != prior:
            raise Refused("saved journal cursor not found; retain state and reconcile the gap")
        ids = ids[1:]
    if len(ids) > PAGE or len(set(ids)) != len(ids) or prior in ids:
        raise Refused("invalid journal cursor page")
    return ids


def matching_lines(journal, ids):
    raw = journal_output([*journal, f"--cursor={ids[0]}", "--output=short-iso",
                          f"--lines=+{len(ids)}", "--show-cursor"])
    # Do not reimplement short-iso, or grep MESSAGE alone. The native
    # rendering keeps prefixes, multiline continuations, and blob handling.
    body, _, footer = raw.rstrip(b"\n").rpartition(b"\n")
    if footer != FOOTER + ids[-1].encode():
        raise Refused("journal page changed during rendering; retain checkpoint")
    result = run(["grep", "-E", "-f", str(PATTERNS)], input=body + b"\n")
    if result.returncode not in (0, 1):
        raise Refused(f"journal alert matcher failed (exit {result.returncode})")
    return [line for line in result.stdout.decode().splitlines()
            if "github inbox alert #" not in line
            or "https://github.com/open-goat/pequalnp-proofs/pull/" in line]


def wait_for_entry(journal, start, prior):
    # Follow is only an idle wake hint. The bounded reads revalidate and
    # render the exact cursor page before anything is saved or announced.
    with subprocess.Popen([*journal, start, "--output=json", "--output-fields=_BOOT_ID",
                           "--follow", "--no-tail"], stdout=subprocess.PIPE) as child:
        try:
            first = child.stdout.readline()
            if prior and first and cursor(first) != prior:
                raise Refused("saved journal cursor not found in follow; retain checkpoint")
            if not first or (prior and not child.stdout.readline()):
                raise Refused("journal follow ended before a new entry; retain checkpoint")
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def wait(path, state):
    journal = ["journalctl", "--user", "--no-pager", "--quiet", "--utc",
               *(f"--user-unit={unit}" for unit in UNITS)]
    if state["journal_file"] is None:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
        if state["boot"] != boot:
            raise Refused("journal boot changed; retain state and reconcile before bootstrapping")
        journal.append(f"--boot={boot}")
    else:
        journal.append(f"--file={state['journal_file']}")
    while True:
        prior = state["cursor"]
        start = f"--cursor={prior}" if prior else f"--since={state['since']}"
        ids = page_cursors(journal, start, prior)
        if not ids:
            wait_for_entry(journal, start, prior)
            continue
        lines = matching_lines(journal, ids)
        state["cursor"] = ids[-1]
        if lines:
            state["pending"] = {"cursor": ids[-1], "lines": lines}
        persist(path, state)
        if lines:
            return state["pending"]


def print_json(data):
    print(json.dumps(data), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="file in the private Ops state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="explicitly bootstrap a new sole receiver")
    init.add_argument("--since", required=True, help="UTC replay boundary, YYYY-MM-DDTHH:MM:SSZ")
    init.add_argument("--journal-file", type=Path, help="use a disposable fixture journal instead of the current boot")
    commands.add_parser("wait", help="complete once one exact page is durably pending")
    commands.add_parser("pending", help="read the pending page and exact ACK cursor without advancing")
    ack = commands.add_parser("ack", help="acknowledge an exact pending page after handling it")
    ack.add_argument("cursor")
    args = parser.parse_args()
    path = args.state.resolve()
    try:
        if args.command == "pending":
            print_json(read_state(path)["pending"])
            return 0
        with exclusive(path):
            if args.command == "init":
                if path.exists():
                    raise Refused("state already exists; no automatic reset")
                when = datetime.strptime(args.since, "%Y-%m-%dT%H:%M:%SZ")
                if when.strftime("%Y-%m-%dT%H:%M:%SZ") != args.since:
                    raise Refused("expected exact UTC replay boundary YYYY-MM-DDTHH:MM:SSZ")
                boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
                journal_file = str(args.journal_file.resolve(strict=True)) if args.journal_file else None
                persist(path, {"version": 1, "since": args.since, "boot": boot,
                               "journal_file": journal_file, "cursor": None, "pending": None})
                return 0
            state = read_state(path)
            pending = state["pending"]
            if args.command == "ack":
                if pending is None or pending["cursor"] != args.cursor:
                    raise Refused("cursor is not the pending page; no ACK recorded")
                state["pending"] = None
                persist(path, state)
                print_json({"ack": args.cursor})
            else:
                pending = pending or wait(path, state)
                print_json({"pending": pending["cursor"], "lines": len(pending["lines"])})
    except (Refused, OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"ops journal wait: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
