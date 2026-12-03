#!/usr/bin/env python3
"""One-shot fallback for the Ops Main's broad journal receiver."""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile


LIFECYCLE = "pnp-ec2-lifecycle.service"
UNITS = (
    "pnp-ec2-desk.service",
    "pnp-ec2-dispatch.service",
    LIFECYCLE,
    "pnp-ec2-github-alerts.service",
    "pnp-ec2-policy.service",
    "pnp-ec2-repair.service",
    "pnp-ec2-prune.service",
    "pnp-ec2-workspace-archive.service",
)
PATTERNS = Path(__file__).with_name("ops-journal-alerts.ere")
PAGE = 16
# Retain the latest distinct ACKed closeouts in ACK order. An older replay
# can alert again; pending pages are never subject to this eviction.
ACK_WINDOW = 8192
IO_TIMEOUT = 15
FOOTER = b"-- cursor: "
CLOSEOUT = re.compile(r"lifecycle grant-ended L-[a-z0-9]+(?:-[a-z0-9]+)+ (.+)")
RUN = re.compile(r"[A-Za-z0-9_.-]+")
GENERATION = re.compile(r"[0-9a-f]{64}")
# Only recognize the producer's positive closeouts. A queued release, an
# elapsed local lease, and unknown notice shapes are not final evidence.
END_EVIDENCE = {
    "lost": "correlated desk HTTP 410 for original lease",
    "inactive": "desk journal: inactive",
    "superseded": "desk journal: superseded",
}
RELEASE_EVIDENCE = {
    "desk release acknowledgment: " + reason
    for reason in ("submitted", "reduced", "exhausted", "hypothesis_too_weak", "missing_lemma",
                   "statement_seems_false", "does_not_elaborate", "out_of_time", "other")
}
NATIVE_PREFIX = re.compile(
    rb"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:?[0-9]{2}"
    rb"(?: [A-Za-z0-9_.@-]+){1,2}(?:\[[0-9]+\])?: "
)
PREFIX_ALERTS = (b"alert", b"failed", b"error")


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


def cursor(entry):
    value = entry["__CURSOR"]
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


def page_entries(journal, start, prior):
    raw = journal_output([*journal, start, "--output=json",
                          "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT",
                          f"--lines=+{PAGE + bool(prior)}"])
    entries = [json.loads(line) for line in raw.splitlines()]
    ids = [cursor(entry) for entry in entries]
    if prior:
        if not ids or ids[0] != prior:
            raise Refused("saved journal cursor not found; retain state and reconcile the gap")
        ids = ids[1:]
        entries = entries[1:]
    if len(ids) > PAGE or len(set(ids)) != len(ids) or prior in ids:
        raise Refused("invalid journal cursor page")
    return ids, entries

def render_page(journal, ids):
    raw = journal_output([*journal, f"--cursor={ids[0]}", "--output=short-iso",
                          f"--lines=+{len(ids)}", "--show-cursor"])
    # Do not reimplement short-iso, or grep MESSAGE alone. The native
    # rendering keeps prefixes, multiline continuations, and blob handling.
    body, _, footer = raw.rstrip(b"\n").rpartition(b"\n")
    if footer != FOOTER + ids[-1].encode():
        raise Refused("journal page changed during rendering; retain checkpoint")
    return body


def closeout(entry):
    message = entry.get("MESSAGE")
    if entry.get("_SYSTEMD_USER_UNIT") != LIFECYCLE or not isinstance(message, str):
        return None
    match = CLOSEOUT.fullmatch(message)
    if not match:
        return None
    payload = match[1]
    try:
        data = json.loads(payload)
        if not isinstance(data, dict) or data.keys() != {"run", "revision", "generation",
                                                        "state", "evidence", "expiry"}:
            return None
        run_name, revision, generation = data["run"], data["revision"], data["generation"]
        state, evidence, expiry = data["state"], data["evidence"], data["expiry"]
        if (not isinstance(run_name, str) or not RUN.fullmatch(run_name)
                or type(revision) is not int or revision < 0
                or not isinstance(generation, str) or not GENERATION.fullmatch(generation)
                or not isinstance(state, str) or not isinstance(evidence, str)
                or type(expiry) not in (int, float) or not 0 < expiry < float("inf")):
            return None
        if (evidence not in RELEASE_EVIDENCE if state == "released"
                else evidence != END_EVIDENCE.get(state)):
            return None
        # The exact producer payload includes gap and expiry too. Refuse to
        # learn lossy JSON (e.g. duplicate keys) or normalize changed evidence.
        if json.dumps(data, separators=(",", ":")) == payload:
            return message
    except (ValueError, RecursionError):
        pass
    return None


def closeout_lines(journal, ids, entries, body, lines):
    """Join positive source entries to unambiguous native alert lines."""
    messages = [closeout(entry) for entry in entries]
    counts = Counter()
    identities = {}
    start = 0
    while start < len(ids):
        if messages[start] is None:
            start += 1
            continue
        end = start + 1
        while end < len(ids) and messages[end] is not None:
            end += 1
        # The full render still covers every row, including intervening
        # feedback. An exact positive span identifies the raw lines we may
        # filter, without guessing by the timestamp, identifier or gap alone.
        span = body if start == 0 and end == len(ids) else render_page(journal, ids[start:end])
        rendered = span.split(b"\n")
        if len(rendered) == end - start:
            for line, message in zip(rendered, messages[start:end]):
                if message is None:
                    continue
                suffix = message.encode("ascii")
                prefix = line[:-len(suffix)]
                if (line.endswith(suffix) and NATIVE_PREFIX.fullmatch(prefix)
                        and not any(word in prefix for word in PREFIX_ALERTS)):
                    text = line.decode("ascii")
                    counts[text] += 1
                    identities[text] = message
        start = end
    if not counts:
        return {}
    matched = Counter(line for line in lines if line in counts)
    # Identical native text from a different unit or context stays visible.
    return {line: sha256(identity.encode("ascii")).hexdigest()
            for line, identity in identities.items() if matched[line] == counts[line]}


def matching_lines(journal, ids, entries, acknowledged):
    body = render_page(journal, ids)
    result = run(["grep", "-E", "-f", str(PATTERNS)], input=body + b"\n")
    if result.returncode not in (0, 1):
        raise Refused(f"journal alert matcher failed (exit {result.returncode})")
    lines = [line for line in result.stdout.decode().splitlines()
             if "github inbox alert #" not in line
             or "https://github.com/open-goat/pequalnp-proofs/pull/" in line]
    if not lines:
        return [], []
    closeouts = closeout_lines(journal, ids, entries, body, lines)
    if not closeouts:
        return lines, []
    lines = [line for line in lines if closeouts.get(line) not in acknowledged]
    return lines, list(dict.fromkeys(closeouts[line] for line in lines if line in closeouts))


def wait_for_entry(journal, start, prior):
    # Follow is only an idle wake hint. The bounded reads revalidate and
    # render the exact cursor page before anything is saved or announced.
    with subprocess.Popen([*journal, start, "--output=json", "--output-fields=_BOOT_ID",
                           "--follow", "--no-tail"], stdout=subprocess.PIPE) as child:
        try:
            first = child.stdout.readline()
            if prior and first and cursor(json.loads(first)) != prior:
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
    acknowledged = set(state.get("acknowledged_closeouts", []))
    while True:
        prior = state["cursor"]
        start = f"--cursor={prior}" if prior else f"--since={state['since']}"
        ids, entries = page_entries(journal, start, prior)
        if not ids:
            wait_for_entry(journal, start, prior)
            continue
        lines, closeouts = matching_lines(journal, ids, entries, acknowledged)
        state["cursor"] = ids[-1]
        if lines:
            state["pending"] = {"cursor": ids[-1], "lines": lines}
        if closeouts:
            state["pending_closeouts"] = {"cursor": ids[-1], "identities": closeouts}
        else:
            state.pop("pending_closeouts", None)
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
                # Older waiters can leave this additive metadata behind on
                # rollback; only the exact pending cursor can teach identities.
                closeouts = state.pop("pending_closeouts", None)
                if closeouts is not None and closeouts["cursor"] == args.cursor:
                    acknowledged = state.setdefault("acknowledged_closeouts", [])
                    acknowledged.extend(closeouts["identities"])
                    del acknowledged[:-ACK_WINDOW]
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
