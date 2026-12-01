#!/usr/bin/env python3
"""Read-only native proof turnover for takes acknowledged in the last --since hours.

The first settled release 200/410 or beat 410 is the first confirmed end reply,
not the time the upstream lease stopped being live. Expiry is the last direct
acknowledgement (take or successful beat) as of that reply; unclocked readbacks
and the mutable lease expiry are not timing evidence. A release's `sent` is its
local reservation before dispatch, not a network timestamp. Root lead finish
uses the exact bound worker's ordinary Done receipt, not a checker or model
completion; the interval to first release reservation does not imply causation.
"""

import argparse
from bisect import bisect_left
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
import time


HOUR_MS = 3_600_000
BINS_MS = (1_000, 5_000, 30_000, 60_000, 300_000, 900_000, HOUR_MS)
END_REPLIES = ("release_200", "release_410", "beat_410")
EXPIRY_RELATIONS = ("before_expiry", "at_expiry", "after_expiry", "unknown")
ROUTE_SHA = re.compile(r"(?:fenced:)?([a-f0-9]{64})")
IDENTITY = re.compile(r"[a-f0-9]{32}")


class SourceError(Exception):
    """Diagnostic safe to show without source paths, rows or SQLite messages."""


@contextmanager
def snapshot(path, label):
    db = None
    try:
        if path.is_symlink() or not path.is_file():
            raise SourceError(f"missing or invalid {label} journal")
        with path.open("rb") as file:
            header = file.read(20)
        # Do not create sidecars as a reader or use immutable=1 (which ignores WAL).
        if header[18:20] == b"\x02\x02" and not all(
            sidecar.is_file() and not sidecar.is_symlink()
            for sidecar in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"))
        ):
            raise SourceError(f"{label} WAL snapshot is unavailable")
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        raise SourceError(f"unavailable or incompatible {label} journal") from exc
    finally:
        if db is not None:
            db.close()


def marker(path, label):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as file:
            data = file.read(65_537)
        if len(data) > 65_536:
            raise ValueError
        return data
    except (OSError, ValueError) as exc:
        raise SourceError(f"missing or invalid {label} marker") from exc


def decoded(data):
    try:
        return json.loads(data)
    except (ValueError, TypeError, RecursionError):
        return None


def desk_takes(db, start, now):
    for row in db.execute("""
        SELECT l.lease,l.gap,l.issued_at,l.terminal,
               a.id,a.kind,a.reply_status,a.sent,a.received,a.outcome
        FROM intake_leases l JOIN intake_attempts a ON a.id=l.take_attempt
        WHERE a.received BETWEEN ? AND ?
    """, (start, now)):
        outcome = decoded(row["outcome"])
        if (row["kind"] == "take" and row["reply_status"] == 200
                and 0 <= row["sent"] <= row["received"]
                and isinstance(outcome, list) and len(outcome) == 5
                and outcome[:4] == ["taken", row["lease"], row["gap"], row["issued_at"]]
                and type(outcome[4]) is int and row["issued_at"] < outcome[4]):
            yield row, outcome[4]
        else:
            yield row, None


def new_distribution():
    return {"samples": 0, "min": None, "max": None, "sum": None, "bins": [0] * (len(BINS_MS) + 1)}


def sample(distribution, elapsed):
    if distribution["samples"]:
        distribution["min"] = min(distribution["min"], elapsed)
        distribution["max"] = max(distribution["max"], elapsed)
        distribution["sum"] += elapsed
    else:
        distribution["min"] = distribution["max"] = distribution["sum"] = elapsed
    distribution["samples"] += 1
    distribution["bins"][bisect_left(BINS_MS, elapsed)] += 1


def desk_turnover(desk, start, now):
    replies = {kind: dict.fromkeys(EXPIRY_RELATIONS, 0) for kind in END_REPLIES}
    ages = {name: new_distribution() for name in (
        "end_before_expiry_ms", "end_after_expiry_ms", "release_reservation_to_reply_ms",
        "root_lead_finish_to_first_release_reservation_ms",
    )}
    counts = dict.fromkeys(("confirmed_takes", "inexact_takes", "without_end_reply_at_cutoff",
                            "without_end_reply_but_snapshot_terminal", "with_release_reservation",
                            "unavailable_worker_journals"), 0)
    releases = {}
    with snapshot(desk / "intake.sqlite3", "desk") as db:
        version = db.execute("SELECT version FROM intake_control WHERE singleton=1").fetchone()
        if version is None or version[0] != 1:
            raise SourceError("incompatible native desk journal version")
        takes = {}
        for take, expiry in desk_takes(db, start, now):
            if expiry is None:
                counts["inexact_takes"] += 1
            else:
                takes[take["lease"]] = (take["id"], take["received"], expiry, take["terminal"])
        counts["confirmed_takes"] = len(takes)
        if not takes:
            return counts, replies, ages, releases
        by_lease = defaultdict(list)
        # The native journal has no full index on attempt lease; scan the relevant
        # attempt ID range once rather than scanning all history per lease.
        for row in db.execute("""
            SELECT id,lease,kind,sent,received,reply_status,outcome
            FROM intake_attempts
            WHERE id>? AND recovered=0 AND (kind='release' OR (kind='beat' AND reply_status IN (200,410)))
            ORDER BY id
        """, (min(take[0] for take in takes.values()),)):
            take = takes.get(row["lease"])
            if take is not None and take[0] < row["id"]:
                by_lease[row["lease"]].append(row)

    for lease, (_, taken, initial_expiry, snapshot_terminal) in takes.items():
        attempts = by_lease.get(lease, ())
        release = next((r for r in attempts if r["kind"] == "release" and r["sent"] <= now), None)
        if release is not None:
            counts["with_release_reservation"] += 1
            if taken <= release["sent"]:
                # intake_work.admission hashes the exact desk lease, not the gap.
                scope = "lease-" + sha256(lease.encode("utf-8")).hexdigest()
                releases[scope] = (taken, release["sent"])
        end = min((r for r in attempts if r["received"] is not None and r["received"] <= now
                   and r["outcome"] == '["ended"]'
                   and (r["reply_status"] == 410 or (r["kind"] == "release" and r["reply_status"] == 200))),
                  key=receipt_order, default=None)
        if end is None:
            counts["without_end_reply_at_cutoff"] += 1
            counts["without_end_reply_but_snapshot_terminal"] += bool(snapshot_terminal)
            continue
        relation = expiry_relation(attempts, taken, initial_expiry, end, ages)
        replies[f'{end["kind"]}_{end["reply_status"]}'][relation] += 1
        if end["kind"] == "release" and taken <= end["sent"] <= end["received"]:
            sample(ages["release_reservation_to_reply_ms"], end["received"] - end["sent"])
    return counts, replies, ages, releases


def receipt_order(row):
    return row["received"], row["id"]


def expiry_relation(attempts, taken, expiry, end, ages):
    received = end["received"]
    if not taken <= end["sent"] <= received:
        return "unknown"
    beat = max((r for r in attempts if r["id"] < end["id"] and r["kind"] == "beat"
                and r["reply_status"] == 200 and r["outcome"] is not None
                and r["received"] is not None and r["received"] <= received),
               key=receipt_order, default=None)
    if beat is not None:
        renewal = decoded(beat["outcome"])
        if (not taken <= beat["sent"] <= beat["received"] <= end["sent"]
                or not isinstance(renewal, list) or len(renewal) != 2 or renewal[0] != "renewed"
                or type(renewal[1]) is not int or renewal[1] <= beat["sent"] or renewal[1] < expiry):
            return "unknown"
        expiry = renewal[1]
    delta = received - expiry
    if delta < 0:
        sample(ages["end_before_expiry_ms"], -delta)
        return "before_expiry"
    if delta > 0:
        sample(ages["end_after_expiry_ms"], delta)
        return "after_expiry"
    return "at_expiry"


def bound_routes(desk, registry, releases):
    owner = marker(registry / "handoff-owner", "registry owner")
    config = marker(desk / "intake-owner.json", "desk owner")
    settings = decoded(config)
    binding = decoded(marker(registry / ".ordinary-slot-owner", "desk binding"))
    if not isinstance(settings, dict) or settings.get("router") != str(registry):
        raise SourceError("desk owner does not name the supplied registry")
    routes = defaultdict(list)
    with snapshot(registry / "handoff.sqlite3", "registry") as db:
        row = db.execute("""
            SELECT identity,(SELECT application_id FROM pragma_application_id),
                   (SELECT user_version FROM pragma_user_version)
            FROM handoff_registry WHERE singleton=1
        """).fetchone()
        if (row is None or not isinstance(row[0], str) or not IDENTITY.fullmatch(row[0])
                or row[0].encode() != owner or tuple(row[1:]) != (0x504E5048, 1)):
            raise SourceError("registry format or identity does not match its marker")
        identity = row[0]
        if binding != {"kind": "native-desk-owner-v1", "state": str(desk),
                       "registry": identity, "config_sha256": sha256(config).hexdigest()}:
            raise SourceError("desk journal does not match the registry owner binding")
        for scope in releases:
            route = db.execute("""
                SELECT g.generation,g.state,g.identity,r.admission_sha256
                FROM handoff_grants r LEFT JOIN handoff_generations g USING (generation)
                WHERE r.grant=?
            """, (scope,)).fetchone()
            if route is not None and (match := ROUTE_SHA.fullmatch(route[3])):
                routes[tuple(route[:3])].append((scope, match[1]))
    return identity, routes


def root_lead_finish(db, scope, sha):
    rows = db.execute("""
        SELECT r.response,a.id FROM admission_receipts r
        JOIN scopes s ON s.id=r.grant_id AND s.kind='grant'
        JOIN agents a ON a.scope=s.id AND a.parent=0 AND a.role='lead'
        WHERE r.grant_id=? AND r.fingerprint=? LIMIT 2
    """, (scope, sha)).fetchall()
    if len(rows) != 1:
        return None
    response = decoded(rows[0][0])
    lead = response.get("data") if isinstance(response, dict) and response.get("ok") is True else None
    if type(lead) is not int or lead <= 0 or lead != rows[0][1]:
        return None
    # Preserve the native lead_finish receipt shape, also for resolved grants.
    # SQLite only tests the self-receipt against the closed allowlist; do not
    # extract arbitrary mailbox bodies, prompts or attempt details.
    ends = db.execute("""
        SELECT t.ended,f.at FROM agents a
        JOIN events e ON e.scope=a.scope AND e.agent=a.id AND e.kind='agent_done' AND e.detail='lead'
        JOIN events f ON f.seq=e.seq+1 AND f.scope=a.scope AND f.agent=a.id
                     AND f.kind='finished' AND f.detail='done'
        JOIN attempts t ON t.id=f.attempt AND t.agent=a.id AND t.lane='control' AND t.phase='finished'
        WHERE a.scope=? AND a.id=? AND a.phase='done'
          AND t.started<=t.ended AND t.ended<=e.at AND e.at<=f.at
          AND (SELECT i.body FROM inbox i WHERE i.recipient=a.id AND i.sender=a.id
               ORDER BY i.id DESC LIMIT 1) IN (
            'Resolution requested: hypothesis_too_weak', 'Resolution requested: missing_lemma',
            'Resolution requested: statement_seems_false', 'Resolution requested: does_not_elaborate',
            'Resolution requested: out_of_time', 'Resolution requested: other')
        LIMIT 2
    """, (scope, lead)).fetchall()
    return tuple(ends[0]) if len(ends) == 1 else None


def worker_finishes(registry, identity, routes, releases, counts, distribution):
    for (generation, state, worker), grants in routes.items():
        try:
            if not isinstance(state, str) or not isinstance(worker, str) or not IDENTITY.fullmatch(worker):
                raise SourceError("invalid worker generation binding")
            root = Path(state)
            if not root.is_absolute() or root.resolve() != root or decoded(
                marker(root / "managed-generation", "worker generation")
            ) != {"version": "managed-v1", "generation": generation, "identity": worker,
                  "router": str(registry), "router_identity": identity}:
                raise SourceError("invalid worker generation binding")
            with snapshot(root / "runtime.sqlite3", "worker") as db:
                for scope, sha in grants:
                    finish = root_lead_finish(db, scope, sha)
                    taken, sent = releases[scope]
                    if finish is not None and taken <= finish[0] <= finish[1] <= sent:
                        sample(distribution, sent - finish[0])
        except (SourceError, OSError, RuntimeError, ValueError):
            counts["unavailable_worker_journals"] += 1


def report(desk, registry, window, now):
    counts, replies, ages, releases = desk_turnover(desk, now - window, now)
    identity, routes = bound_routes(desk, registry, releases)
    worker_finishes(registry, identity, routes, releases, counts,
                    ages["root_lead_finish_to_first_release_reservation_ms"])
    return {
        "window_ms": window,
        "counts": counts,
        "first_end_reply_by_expiry_relation": replies,
        "timing_bin_upper_ms_inclusive": [*BINS_MS, None],
        "timings": ages,
        "notes": [
            "Cohort is native takes acknowledged in the window; earlier takes are excluded. Desk, registry and worker SQLite snapshots are independent.",
            "Expiry compares local reply receipt with the last direct acknowledged deadline, not the time or cause of desk loss. Unknown means clock or acknowledgement evidence is inconsistent.",
            "Without an end reply, no expiry comparison or inferred terminal clock is reported. The terminal snapshot flag is untimed, not historical evidence as of cutoff.",
            "Desk sent is the request reservation. The reply timing uses only the first end reply if it is a release; a worker finish can join an exact reservation even without a reply.",
            "A missing, unbound or unmatched worker receipt contributes no finish timing. Empty distributions have null timing statistics.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desk-state", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--since", type=float, metavar="HOURS", required=True)
    args = parser.parse_args()
    now = time.time_ns() // 1_000_000
    window = args.since * HOUR_MS
    if not math.isfinite(window) or not 1 <= window <= now:
        parser.error("--since must describe a positive window within Unix time (at least one millisecond)")
    try:
        result = report(args.desk_state.resolve(strict=True), args.registry.resolve(strict=True), int(window), now)
    except SourceError as exc:
        parser.exit(1, f"proof-turnover: {exc}\n")
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
        parser.exit(1, "proof-turnover: unavailable or incompatible native data sources\n")
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
