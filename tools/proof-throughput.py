#!/usr/bin/env python3
"""Report aggregate native proof throughput; offline unless exact GitHub readback is requested."""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
import time

import proof_acceptance


HOUR_MS = 3_600_000
BINS_MS = (1_000, 5_000, 30_000, 60_000, 300_000, 900_000, HOUR_MS)
LANES = ("model", "build", "verify")
HEX32 = re.compile(r"[a-f0-9]{32}")
HEX64 = re.compile(r"[a-f0-9]{64}")


class SourceError(Exception):
    """Safe diagnostic: never include a source path, row, or raw SQLite error."""


def lease_scope(lease):
    # intake_work.admission hashes the exact desk lease, not the gap or take ID.
    return "lease-" + sha256(lease.encode("utf-8")).hexdigest()


def route_fingerprint(stored):
    prefix, sep, fingerprint = stored.partition(":")
    if not sep:
        prefix, fingerprint = "routed", prefix
    elif prefix not in ("fenced", "unrouted"):
        return None, None
    return (prefix, fingerprint) if HEX64.fullmatch(fingerprint) else (None, None)


@contextmanager
def snapshot(path, label):
    db = None
    try:
        # Do not use immutable=1: it would defeat the live WAL snapshot.
        # Refuse a WAL database without pre-existing sidecars so a reader does
        # not initialize them in a state directory. Offline copies can use a
        # SQLite backup in rollback-journal mode.
        if path.is_symlink() or not path.is_file():
            raise SourceError(f"missing or invalid {label} journal")
        with path.open("rb") as file:
            header = file.read(20)
        if header[18:20] == b"\x02\x02" and not all(
            Path(str(path) + suffix).is_file() and not Path(str(path) + suffix).is_symlink()
            for suffix in ("-wal", "-shm")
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
    except (ValueError, RecursionError):
        return None


def registry_data(desk, registry, scopes):
    owner = marker(registry / "handoff-owner", "registry owner")
    config = marker(desk / "intake-owner.json", "desk owner")
    binding = decoded(marker(registry / ".ordinary-slot-owner", "desk binding"))
    settings = decoded(config)
    if not isinstance(settings, dict) or settings.get("router") != str(registry):
        raise SourceError("desk owner does not name the supplied registry")
    with snapshot(registry / "handoff.sqlite3", "registry") as db:
        row = db.execute("""
            SELECT identity, (SELECT application_id FROM pragma_application_id),
                   (SELECT user_version FROM pragma_user_version)
            FROM handoff_registry WHERE singleton=1
        """).fetchone()
        if (row is None or not HEX32.fullmatch(row[0]) or row[0].encode() != owner
                or tuple(row[1:]) != (0x504E5048, 1)):
            raise SourceError("registry format or identity does not match its marker")
        identity = row[0]
        if binding != {"kind": "native-desk-owner-v1", "state": str(desk),
                       "registry": identity, "config_sha256": sha256(config).hexdigest()}:
            raise SourceError("desk journal does not match the registry owner binding")
        workers = db.execute("SELECT generation,state,identity FROM handoff_generations").fetchall()
        assignments = defaultdict(list)
        routes = set()
        for scope in scopes:
            row = db.execute("SELECT generation,admission_sha256 FROM handoff_grants WHERE grant=?",
                             (scope,)).fetchone()
            if row is not None:
                routes.add(scope)
                assignments[row[0]].append((scope, row[1]))
    if assignments.keys() - {worker[0] for worker in workers}:
        raise SourceError("desk grant is routed to an unregistered generation")
    return identity, workers, assignments, routes


def is_taken(row):
    outcome = decoded(row["outcome"])
    return (row["kind"] == "take" and row["reply_status"] == 200
            and isinstance(outcome, list) and len(outcome) == 5
            and outcome[:4] == ["taken", row["lease"], row["gap"], row["issued_at"]]
            and type(outcome[4]) is int and row["issued_at"] < outcome[4] <= row["expires_at"])


def desk_data(desk, start, now):
    with snapshot(desk / "intake.sqlite3", "desk") as db:
        version = db.execute("SELECT version FROM intake_control WHERE singleton=1").fetchone()
        if version is None or version[0] != 1:
            raise SourceError("incompatible native desk journal version")
        takes = db.execute("""
            SELECT count(*), coalesce(sum(CASE WHEN reply_status=200
                     AND CASE WHEN json_valid(outcome) THEN json_extract(outcome,'$[0]') END='empty'
                     AND received BETWEEN sent AND ?
                     THEN 1 ELSE 0 END),0),
                   coalesce(sum(CASE WHEN received IS NULL OR received>? THEN 1 ELSE 0 END),0),
                   min(sent), max(sent)
            FROM intake_attempts WHERE kind='take' AND sent BETWEEN ? AND ?
        """, (now, now, start, now)).fetchone()
        intake = dict(zip(("attempts_sent", "confirmed_empty_replies_at_cutoff",
                           "without_recorded_reply_at_cutoff", "first_send_ms", "last_send_ms"), takes))
        has_repairs = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='intake_repairs'").fetchone()
        repair_join = """LEFT JOIN intake_repairs r ON r.id=(
                SELECT id FROM intake_repairs WHERE pr=p.pr_number AND phase='confirmed'
                ORDER BY id DESC LIMIT 1)""" if has_repairs else ""
        head = "CASE WHEN r.id IS NULL THEN p.commit_sha ELSE r.new_head END" if has_repairs else "p.commit_sha"
        blob = "CASE WHEN r.id IS NULL THEN p.blob_sha ELSE r.new_blob END" if has_repairs else "p.blob_sha"
        leases = {}
        rows = db.execute(f"""
            SELECT l.lease,l.gap,l.issued_at,l.expires_at,l.admitted,l.closed,l.terminal,
                   a.id,a.kind,a.reply_status,a.received,a.sent,a.outcome,
                   p.phase AS publication,p.pr_number,{head} AS commit_sha,{blob} AS blob_sha
            FROM intake_leases l LEFT JOIN intake_attempts a ON a.id=l.take_attempt
            LEFT JOIN intake_publication p ON p.lease=l.lease AND p.gap=l.gap
            {repair_join}
            WHERE l.closed=0 OR a.received>=? OR a.received IS NULL
        """, (start,))
        gaps = Counter()
        for row in rows:
            if not is_taken(row) or type(row["received"]) is not int:
                gaps["lease_without_exact_confirmed_take"] += 1
                continue
            if row["received"] > now:
                gaps["take_after_report_cutoff"] += 1
                continue
            scope = lease_scope(row["lease"])
            closeout = db.execute("""
                SELECT kind,reason,outcome,sent,received
                FROM intake_attempts
                WHERE lease=? AND id>? AND (
                    (kind='release' AND reason='submitted') OR
                    (outcome=json_array('ended') AND (
                        (kind='release' AND reply_status IN (200,410)) OR
                        (kind='beat' AND reply_status=410))))
            """, (row["lease"], row["id"])).fetchall()
            leases[scope] = (row, closeout)
        gaps["publication_without_matching_native_lease"] = db.execute("""
            SELECT count(*) FROM intake_publication p LEFT JOIN intake_leases l
            ON p.lease=l.lease AND p.gap=l.gap WHERE l.lease IS NULL
        """).fetchone()[0]
    return leases, gaps, intake


def distribution(samples):
    ordered = sorted(samples)
    n = len(ordered)
    total = sum(ordered) if n else None
    return {
        "samples": n,
        "min": ordered[0] if n else None,
        "p50": ordered[(n - 1) // 2] if n else None,
        "p95": ordered[(95 * n + 99) // 100 - 1] if n else None,
        "sum": total,
        "mean": total / n if n else None,
        "bins": [sum(lower < x <= upper for x in ordered)
                 for lower, upper in zip((-1, *BINS_MS), (*BINS_MS, math.inf))],
    }


def unique_event(db, scope, agent, kind, detail):
    rows = db.execute("""
        SELECT at FROM events WHERE scope=? AND agent=? AND kind=? AND detail=? LIMIT 2
    """, (scope, agent, kind, detail)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def admitted_lead(db, scope, fingerprint):
    row = db.execute("""
        SELECT response,s.phase FROM admission_receipts r JOIN scopes s ON s.id=r.grant_id
        WHERE r.grant_id=? AND r.fingerprint=? AND s.kind='grant'
    """, (scope, fingerprint)).fetchone()
    response = decoded(row[0]) if row is not None else None
    lead = response.get("data") if isinstance(response, dict) and response.get("ok") is True else None
    if type(lead) is not int or lead <= 0:
        return None
    leads = db.execute("SELECT id FROM agents WHERE scope=? AND parent=0 AND role='lead' LIMIT 2",
                       (scope,)).fetchall()
    return (lead, row[1]) if len(leads) == 1 and leads[0][0] == lead else None


def add_elapsed(samples, gaps, name, start, end, earliest, now):
    if type(start) is int and type(end) is int and earliest <= start <= end <= now:
        samples[name].append(end - start)
    else:
        gaps[name + "_unsampled"] += 1


def worker_data(db, scope, stored, row, now, samples, counts, gaps, lanes, model_metrics):
    mode, fingerprint = route_fingerprint(stored)
    if mode is None:
        gaps["invalid_route_fingerprint"] += 1
        return None
    if mode == "unrouted":
        counts["unrouted_fences"] += 1
        return False
    admission = admitted_lead(db, scope, fingerprint)
    if admission is None:
        gaps["route_without_exact_worker_admission"] += 1
        return None
    lead, scope_phase = admission
    counts["managed_admissions"] += 1
    counts["managed_admissions_without_desk_ack"] += not row["admitted"]
    take = row["received"]
    admitted = unique_event(db, scope, lead, "agent_created", "lead")
    add_elapsed(samples, gaps, "take_to_managed_admission_ms", take, admitted, take, now)
    if mode == "fenced":
        resolved = unique_event(db, scope, 0, "grant_resolved",
                                "exact native lease is no longer eligible for work")
        add_elapsed(samples, gaps, "managed_admission_to_native_worker_resolution_ms",
                    admitted, resolved, take, now)
    # Logical scope occupancy, not process capacity or busy worker time.
    # Resolve can also be issued administratively; use its scope event even
    # if it lacks the specifically native resolution reason.
    if scope_phase == "resolved":
        resolution = db.execute("""
            SELECT at FROM events WHERE scope=? AND agent=0 AND kind='grant_resolved' LIMIT 2
        """, (scope,)).fetchall()
        stop = resolution[0][0] if len(resolution) == 1 else None
        if type(stop) is int and stop > now:
            counts["occupied_proof_leads_right_censored"] += 1
            stop = now
    elif scope_phase == "open" and mode == "routed" and not row["terminal"]:
        counts["occupied_proof_leads_right_censored"] += 1
        stop = now
    else:
        stop = None
    add_elapsed(samples, gaps, "occupied_proof_lead_ms", admitted, stop, take, now)
    for attempt, agent, lane, phase, began, ended in db.execute("""
        SELECT t.id,t.agent,t.lane,t.phase,t.started,t.ended
        FROM agents a JOIN attempts t ON t.agent=a.id
        WHERE a.scope=? AND t.lane IN ('model','build','verify') AND t.started<=?
    """, (scope, now)):
        if began < take:
            gaps["attempt_before_exact_take"] += 1
            continue
        totals = lanes[lane]
        totals["started"] += 1
        events = defaultdict(list)
        for event in db.execute("""
            SELECT kind,at,detail,queue_ms,run_ms FROM events
            WHERE attempt=? AND scope=? AND agent=? AND kind IN ('started','finished')
        """, (attempt, scope, agent)):
            events[event[0]].append(event)
        starts = events["started"]
        queued = starts[0][3] if len(starts) == 1 and tuple(starts[0][1:3]) == (began, lane) else None
        if type(queued) is int and queued >= 0:
            samples[lane + "_queue_ms"].append(queued)
        else:
            gaps[lane + "_queue_ms_unsampled"] += 1
        if phase == "running" or (ended is not None and ended > now):
            totals["right_censored_at_cutoff"] += 1
            samples[lane + "_open_age_ms"].append(now - began)
        elif phase in ("cancelled", "uncertain"):
            totals[phase] += 1
        elif phase == "finished":
            totals["finished"] += 1
            add_elapsed(samples, gaps, lane + "_wall_ms", began, ended, take, now)
            if lane == "model":
                first = (db.execute("SELECT first_token_ms FROM model_metrics WHERE attempt=?",
                                    (attempt,)).fetchone() if model_metrics else None)
                if (first is not None and type(first[0]) is int and type(ended) is int
                        and 0 <= first[0] <= ended - began):
                    samples["model_first_text_ms"].append(first[0])
                else:
                    gaps["model_first_text_ms_unsampled"] += 1
            stops = events["finished"]
            run = (stops[0][4] if len(stops) == 1 and ended is not None
                   and began <= ended <= stops[0][1] <= now else None)
            # Local transitions also write zero: zero cannot identify a sampled worker run.
            if type(run) is int and run > 0:
                samples[lane + "_recorded_run_ms"].append(run)
            else:
                gaps[lane + "_recorded_run_ms_unsampled"] += 1
        else:
            gaps["unknown_attempt_phase"] += 1
    return True


DESK_TIMINGS = (
    "desk_take_wire_ms", "take_to_managed_admission_ms",
    "managed_admission_to_native_worker_resolution_ms", "take_to_confirmed_desk_end_reply_ms",
    "desk_end_wire_ms", "take_to_submitted_release_reservation_upper_bound_ms",
    "open_take_age_ms", "carry_in_open_take_age_ms", "occupied_proof_lead_ms",
    "model_first_text_ms",
)
LANE_MEASURES = ("queue", "wall", "recorded_run", "open_age")
GAP_NAMES = (
    "lease_without_exact_confirmed_take", "take_after_report_cutoff",
    "publication_without_matching_native_lease", "take_without_registry_route",
    "desk_ack_without_exact_worker_admission", "invalid_route_fingerprint",
    "route_without_exact_worker_admission", "attempt_before_exact_take", "unknown_attempt_phase",
    "terminal_without_unique_confirmed_end_reply_in_window",
    *(name + "_unsampled" for name in DESK_TIMINGS if "_age_" not in name),
    *(f"{lane}_{measure}_ms_unsampled" for lane in LANES for measure in LANE_MEASURES
      if measure != "open_age"),
)


def report(desk, registry, since_hours, now, *, published_candidates=None):
    """Build a sanitized report; optionally collect private exact PR join keys."""
    start = now - int(since_hours * HOUR_MS)
    leases, gaps, intake = desk_data(desk, start, now)
    cohort = {scope: row for scope, (row, _) in leases.items() if row["received"] >= start}
    identity, workers, assignments, routes = registry_data(desk, registry, cohort)
    counts = Counter(dict.fromkeys((
        "confirmed_desk_takes", "desk_admission_acks", "managed_admissions",
        "managed_admissions_without_desk_ack", "unrouted_fences", "confirmed_publications",
        "pending_publications", "closed_desk_leases", "open_desk_leases",
        "carry_in_open_desk_leases", "open_desk_lease_already_terminal",
        "confirmed_desk_end_replies", "confirmed_publications_with_exact_worker_admission",
        "occupied_proof_leads_right_censored",
    ), 0))
    samples = defaultdict(list)
    lanes = {lane: Counter(dict.fromkeys(("started", "finished", "cancelled", "uncertain",
                                         "right_censored_at_cutoff"), 0)) for lane in LANES}
    counts["confirmed_desk_takes"] = len(cohort)
    gaps["take_without_registry_route"] = len(cohort.keys() - routes)
    candidates = []
    missing_admission_coverage = False
    for scope, (row, closeout) in leases.items():
        take = row["received"]
        if scope not in cohort:
            counts["carry_in_open_desk_leases"] += 1
            if not row["terminal"]:
                samples["carry_in_open_take_age_ms"].append(now - take)
            continue
        counts["desk_admission_acks"] += row["admitted"]
        add_elapsed(samples, gaps, "desk_take_wire_ms", row["sent"], take, 0, now)
        if row["closed"]:
            counts["closed_desk_leases"] += 1
        else:
            counts["open_desk_leases"] += 1
            # An already terminal lease is not right-censored as to desk end.
            counts["open_desk_lease_already_terminal"] += row["terminal"]
            if not row["terminal"]:
                samples["open_take_age_ms"].append(now - take)
        terminal = [end for end in closeout if end["outcome"] == '["ended"]']
        if (len(terminal) == 1 and type(terminal[0]["received"]) is int
                and terminal[0]["received"] <= now):
            end = terminal[0]
            counts["confirmed_desk_end_replies"] += 1
            add_elapsed(samples, gaps, "take_to_confirmed_desk_end_reply_ms", take, end["received"], take, now)
            add_elapsed(samples, gaps, "desk_end_wire_ms", end["sent"], end["received"], take, now)
        elif row["terminal"]:
            gaps["terminal_without_unique_confirmed_end_reply_in_window"] += 1
        if row["publication"] == "confirmed" and row["pr_number"] > 0:
            counts["confirmed_publications"] += 1
            # The owner can reserve a submitted release only after it
            # verifies the exact publication; this is not its timestamp.
            sent = [end["sent"] for end in closeout if end["kind"] == "release"
                    and end["reason"] == "submitted" and take <= end["sent"] <= now]
            add_elapsed(samples, gaps, "take_to_submitted_release_reservation_upper_bound_ms",
                        take, min(sent) if sent else None, take, now)
        elif row["publication"] is not None:
            counts["pending_publications"] += 1
    for generation, state, worker in workers:
        root = Path(state)
        if not root.is_absolute() or root.resolve() != root or not HEX32.fullmatch(worker):
            raise SourceError("invalid registered generation binding")
        if decoded(marker(root / "managed-generation", "worker generation")) != {
            "version": "managed-v1", "generation": generation, "identity": worker,
            "router": str(registry), "router_identity": identity,
        }:
            raise SourceError("worker journal does not match its registered generation")
        with snapshot(root / "runtime.sqlite3", "worker") as db:
            # Verify required worker schema even when the cohort has no grant here.
            db.execute("""SELECT r.grant_id,r.fingerprint,r.response,s.id,s.kind,a.id,a.scope,
                          s.phase,a.parent,a.role,t.id,t.agent,t.lane,t.phase,t.started,
                          t.ended,e.scope,e.agent,e.at,e.kind,
                          e.detail,e.attempt,e.queue_ms,e.run_ms FROM admission_receipts r, scopes s,
                          agents a, attempts t, events e LIMIT 0""")
            model_metrics = db.execute("""SELECT 1 FROM pragma_table_info('model_metrics')
                WHERE name='first_token_ms'""").fetchone() is not None
            for scope, fingerprint in assignments[generation]:
                row = cohort[scope]
                joined = worker_data(db, scope, fingerprint, row, now, samples, counts, gaps, lanes, model_metrics)
                if joined is None:
                    missing_admission_coverage = True
                if joined and row["admitted"] and row["publication"] == "confirmed":
                    counts["confirmed_publications_with_exact_worker_admission"] += 1
                    if published_candidates is not None:
                        candidates.append((row["pr_number"], row["gap"], row["commit_sha"], row["blob_sha"]))
    gaps["desk_ack_without_exact_worker_admission"] = (
        counts["desk_admission_acks"] - counts["managed_admissions"]
        + counts["managed_admissions_without_desk_ack"]
    )
    timing_names = (*DESK_TIMINGS, *(f"{lane}_{measure}_ms" for lane in LANES
                                   for measure in LANE_MEASURES))
    exposed = not (
        missing_admission_coverage or gaps["desk_ack_without_exact_worker_admission"]
        or gaps["lease_without_exact_confirmed_take"] or gaps["occupied_proof_lead_ms_unsampled"]
        or counts["confirmed_publications"] != counts["confirmed_publications_with_exact_worker_admission"]
    )
    if published_candidates is not None:
        published_candidates.extend(candidates)
    return {
        "schema_version": 1,
        "window": {"from_ms_inclusive": start, "through_ms_inclusive": now,
                   "cohort": "exact confirmed desk takes by local reply receipt"},
        "registered_worker_journals": len(workers),
        "counts": dict(counts),
        "desk_intake_observations": intake,
        "worker_attempt_counts": lanes,
        "timing_bin_upper_ms_inclusive": [*BINS_MS, None],
        "timings_ms": {name: distribution(samples[name]) for name in timing_names},
        "gaps": {name: gaps[name] for name in GAP_NAMES},
        "publication_confirmed_at": None,
        "independently_checked_prs": None,
        "worker_hours": None,
        "occupied_proof_lead_hours": sum(samples["occupied_proof_lead_ms"]) / HOUR_MS if exposed else None,
        "completed_checked_prs_per_worker_hour": None,
        "notes": [
            "Counts are by take cohort, not by date of publication or closeout. Status reflects independent SQLite snapshots; concurrent writes can leave joins incomplete.",
            "Managed admission is timed by the exact receipt lead's creation event in its admission transaction; the desk acknowledgement flag has no timestamp.",
            "Desk end reply is a settled release (200/410) or beat (410); readback-only termination and closed flag have no clock. Open ages are right-censored; prior open takes are not added to the cohort.",
            "Attempt wall time is claim to durable finish, not provider-only or Lean-only time. Queue is the dispatcher sample, and run is the separate positive worker sample; local transitions also record zero. Interrupted attempts are not completion samples.",
            "Model first-text timing is the provider bridge sample; it does not include time waiting for a worker claim.",
            "Lean build is the build lane; verify is a separate local build-plus-checker pipeline and has no persisted phase split.",
            "Publication confirmation is exact native PR readback, not independent checker acceptance. It has no persisted timestamp; a submitted-release reservation only bounds it from above.",
            "Occupied proof-lead hours measure logical cohort scopes from lead creation to grant resolution or the report cutoff for open scopes. They are null when exact admission or scope clock coverage is incomplete; they do not measure provisioned worker capacity.",
            "The native journals have no independent checked-PR ledger or provisioned worker-capacity history.",
        ],
    }


def with_github_acceptance(result, candidates, desk, now):
    config = decoded(marker(desk / "intake-owner.json", "desk owner"))
    holder = config.get("handle") if isinstance(config, dict) else None
    if not isinstance(holder, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", holder):
        raise SourceError("invalid native holder binding")
    # Never count two records of a candidate as two independently checked PRs.
    by_pr = defaultdict(set)
    for row in candidates:
        by_pr[row[0]].add(row)
    exact = [next(iter(rows)) for rows in by_pr.values() if len(rows) == 1]
    accepted, coverage = proof_acceptance.observe(sorted(exact, key=lambda row: row[0]), holder)
    landed = [at for at in accepted.values() if at <= now]
    hours = result["occupied_proof_lead_hours"]
    publications = result["counts"]["confirmed_publications"]
    result["github_acceptance"] = {
        **coverage, "observed_exact_main_merges_at_cutoff": len(landed),
        "merged_after_cutoff": len(accepted) - len(landed),
        "native_confirmed_publications": publications,
        "conflicting_pr_bindings": len(by_pr) - len(exact),
        "observed_merges_per_occupied_proof_lead_hour_lower_bound": (
            len(landed) / hours if hours and (coverage["queried"] > coverage["unavailable"] or not publications)
            else None
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desk-state", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--since", type=float, metavar="HOURS", required=True)
    parser.add_argument("--github-accepted", action="store_true", help="bounded exact GitHub merge readback")
    args = parser.parse_args()
    now = time.time_ns() // 1_000_000
    if not math.isfinite(args.since) or not 1 <= args.since * HOUR_MS <= now:
        parser.error("--since must describe a positive window within Unix time (at least one millisecond)")
    try:
        desk = args.desk_state.resolve(strict=True)
        candidates = [] if args.github_accepted else None
        result = report(desk, args.registry.resolve(strict=True), args.since, now, published_candidates=candidates)
        if candidates is not None:
            with_github_acceptance(result, candidates, desk, now)
    except SourceError as exc:
        parser.exit(1, f"proof-throughput: {exc}\n")
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, OverflowError):
        parser.exit(1, "proof-throughput: unavailable or incompatible native data sources\n")
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
