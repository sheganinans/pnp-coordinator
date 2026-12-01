#!/usr/bin/env python3
"""Render a private candidate from an Ops-supplied offline snapshot, not authority to run."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from uuid import UUID


HANDLE = "sheganinans"  # The retired Omp desk's fixed handle.
GAP = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)+")
SHA = re.compile(r"[a-f0-9]{64}")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                   r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
REASONS = {"submitted", "hypothesis_too_weak", "missing_lemma", "statement_seems_false",
           "does_not_elaborate", "out_of_time", "other"}

# SHA-256 of sqlite_schema.sql with whitespace collapsed, from a43acf1's
# intake_journal, intake_publish and intake_repair DDL. The stopped-handback
# table is lazy. Other versions, even additive ones, are not inferred.
SCHEMA = {
    "intake_attempts": "918514b0db9d6a8a26445bf9e644ff010dbab1c10cb96e9324e7478188ec84c6",
    "intake_control": "70821635e5611c2f12b22bea6ddd2c5c7e9befd60d2c03959a63fa24d5e09bf1",
    "intake_leases": "1cefcc1707b1409bf90cde19b9793ffb48f2aa14a7700672973182bc9f7e2c9d",
    "intake_one_lease_mutation": "df08bdcb38a551f20068c071eacb99e663059caab370198afcac4e27faf55783",
    "intake_one_repair": "93c4216c1ec1185b3adb006f842111f9a0966bb41ddaad856c6b8837b0d8fbc6",
    "intake_open_attempts": "00b0911ec7e8e4eb1a42be92823c26ea461e3ef705e1baa7c0de6aa9395235ea",
    "intake_open_leases": "ca423a36e1b7ca5d84f2882f2c031b1c3440d60722f43b9a70bd076a7c84f474",
    "intake_publication": "785d2407a01dc4d8ba8bc1095591cb95f05c752f7cfdd6114710ebc07604584e",
    "intake_publication_outstanding": "1433b3d6d81704a9bf47a66fbb55eece0da0ff80a0b8a0a4e91a8557ad502617",
    "intake_repair_history": "435321a6e309ef86aaa34e0d785210b39a98cab2b8678b43421befa45291b587",
    "intake_repairs": "94b391ee145f0291fb185b061fc8657a4d20770b4d133f3cde5404048f85adb7",
    "intake_take_levels": "841e613c230f1357b929dd0adb79c5e29375a17d58bd41f1da7a8ccdd1054660",
}
STOPPED_HANDBACK = "f9157eef71ef24b1285ec0cc7e306f07ad3e04a24fd9de1856fb930cf7f2a003"


class Invalid(ValueError):
    pass


def require(ok, reason="inconsistent native evidence"):
    if not ok:
        raise Invalid(reason)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def pairs(items):
    value = dict(items)
    require(len(value) == len(items), "duplicate JSON field")
    return value


def invalid_constant(_):
    raise Invalid("non-finite JSON number")


def decode(raw):
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)


def obj(value):
    require(isinstance(value, dict))
    return value


def uuid_ok(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def stamp(value):
    require(isinstance(value, str) and STAMP.fullmatch(value))
    if value[-1] != "Z":
        require(int(value[-5:-3]) <= 23 and int(value[-2:]) <= 59)
    elapsed = datetime.fromisoformat(value.replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    ms = (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000
    require(ms >= 1)
    return ms


def aliases(value, lease, gap, level):
    for key, expected in (("lease_id", lease), ("gap_id", gap), ("kind", "prove"), ("level", level),
                          ("handle", HANDLE), ("owner", HANDLE), ("owner_handle", HANDLE)):
        require(key not in value or value[key] == expected)
    for key in ("shard", "shard_id", "shard_index", "shard_count", "shard_total"):
        require(value.get(key) is None)
    require(value.get("sharded", False) is False)


def gap_alias(value, gap):
    if isinstance(value, dict):
        require(value.get("id") == gap)
        require(all(value.get(key, HANDLE) == HANDLE for key in ("handle", "owner", "owner_handle")))
    else:
        require(value == gap)


def grant(raw, level):
    body = obj(decode(raw))
    lease = obj(body["lease"])
    gap = obj(body["gap"])
    terms = obj(lease["terms"])
    token, target = lease["id"], gap["id"]
    require(uuid_ok(token) and isinstance(target, str) and len(target) <= 160 and GAP.fullmatch(target))
    require(terms["kind"] == "prove" and terms["level"] == level)
    require(type(terms["points"]) is int and terms["points"] >= 0 and type(terms["reductions_open"]) is bool)
    for value in (body, lease, gap, terms):
        aliases(value, token, target, level)
        require(value.get("granted", True) is True)
    if "gap" in lease:
        gap_alias(lease["gap"], target)
    stem = target.replace("-", "_")
    require(gap["file"] == f"lean/PEqualNP/Outside/{stem}.lean" and gap["module"] == f"PEqualNP.Outside.{stem}")
    require(isinstance(gap["statement"], str) and gap["statement"].strip())
    require(isinstance(gap["imports"], list) and all(isinstance(module, str) and re.fullmatch(
        r"(?:PEqualNP|Mathlib)(?:\.[A-Za-z0-9_]+)*", module) for module in gap["imports"]))
    issued, expires = stamp(terms["issued_at"]), stamp(lease["expires_at"])
    require(issued < expires)
    return token, target, issued, expires, terms


def hard_end(row, outcome):
    require(len(outcome) == 9 and row["reply_status"] == 200)
    _, token, captured, owner, evidence, status, received, terminal, raw = outcome
    require(all(isinstance(value, str) and SHA.fullmatch(value) for value in (captured, owner, evidence, terminal)))
    require(type(status) is int and status == 200 and type(received) is int
            and row["sent"] <= row["received"] < received <= (1 << 63) - 1)
    require(isinstance(raw, str) and digest(raw) == terminal and digest(row["reply_body"]) == captured)
    granted, gap, issued, _, terms = grant(row["reply_body"], "hard")
    require(token == granted)
    body = obj(decode(raw))
    aliases(body, token, gap, "hard")
    require(body["lease"] == token and body["gap"] == gap and body["handle"] == HANDLE
            and body["live"] is False and body["terms"] == terms and body["issued_at"] == terms["issued_at"])
    require(body.get("expires_at") is None or stamp(body["expires_at"]) > issued)
    return token


def mutation(row, lease, outcome):
    token, gap, level = lease["lease"], lease["gap"], lease["level"]
    body = obj(decode(row["reply_body"]))
    aliases(body, token, gap, level)
    if "gap" in body:
        gap_alias(body["gap"], gap)
    nested = body.get("lease")
    if "lease" in body:
        if isinstance(nested, dict):
            require(nested["id"] == token)
            aliases(nested, token, gap, level)
            if "gap" in nested:
                gap_alias(nested["gap"], gap)
        else:
            require(nested == token)
    require(body.get("released", gap) == gap and type(body.get("withdrawn", False)) is bool)
    if row["kind"] == "release":
        require(outcome == ["ended"] and row["reason"] in REASONS and row["reason"] == lease["release_reason"])
        require(row["reply_status"] == 410 or (row["reply_status"] == 200 and body["released"] == gap
                                                and body["reason"] == row["reason"]))
    elif outcome == ["ended"]:
        require(row["reply_status"] == 410)
    else:
        require(row["reply_status"] == 200 and isinstance(nested, dict) and len(outcome) == 2
                and outcome[0] == "renewed" and type(outcome[1]) is int
                and stamp(nested["expires_at"]) == outcome[1] > row["sent"])


def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "expected an owner-only regular input file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def standalone(path):
    for suffix in ("-wal", "-shm", "-journal"):
        require(not os.path.lexists(str(path) + suffix), "native SQLite sidecar present; use a standalone snapshot")


def read_native(path):
    with private_file(path) as original:
        before = os.fstat(original.fileno())
        standalone(path)
        # immutable prevents even read transactions from creating sidecars.
        # It is safe only on the offline, checkpointed snapshot Ops supplies.
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            result = inspect(db)
        standalone(path)
        after = path.stat(follow_symlinks=False)
        require(all(getattr(before, key) == getattr(after, key) for key in
                    ("st_dev", "st_ino", "st_mode", "st_uid", "st_size", "st_mtime_ns", "st_ctime_ns")),
                "native snapshot changed while reading")
        return result


def inspect(db):
    schema = {name: digest(" ".join(sql.split())) for name, sql in db.execute(
        "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL")}
    require(schema.pop("intake_stopped_handbacks", STOPPED_HANDBACK) == STOPPED_HANDBACK and schema == SCHEMA,
            "unsupported native schema; expected a43acf1 intake.sqlite3")
    require(db.execute("PRAGMA user_version").fetchone()[0] == 0
            and db.execute("PRAGMA application_id").fetchone()[0] == 0,
            "unsupported native schema version")
    require([row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"]
            and db.execute("PRAGMA foreign_key_check").fetchone() is None, "inconsistent native SQLite journal")
    controls = db.execute("SELECT * FROM intake_control").fetchall()
    require(len(controls) == 1 and controls[0]["singleton"] == controls[0]["version"] == 1)
    control = controls[0]
    require(control["armed"] == 0, "native intake is armed")
    blockers = (
        ("intake_attempts WHERE outcome IS NULL", "pending native desk effect"),
        ("intake_leases WHERE terminal<>1 OR halted<>1 OR closed<>1", "held or unfinished native original"),
        ("intake_publication WHERE phase<>'confirmed'", "pending native publication"),
        ("intake_repairs WHERE phase NOT IN ('confirmed','failed')", "pending native repair"),
        ("intake_publication p LEFT JOIN intake_leases l ON l.lease=p.lease "
         "WHERE l.lease IS NULL OR p.gap<>l.gap OR l.admitted<>1", "inconsistent native publication binding"),
        ("intake_repairs r LEFT JOIN intake_publication p ON p.lease=r.lease "
         "WHERE p.lease IS NULL OR p.gap<>r.gap OR p.pr_number<>r.pr", "inconsistent native repair binding"),
        ("intake_take_levels v JOIN intake_attempts a ON a.id=v.attempt_id WHERE a.kind<>'take'",
         "inconsistent native selector binding"),
    )
    for predicate, reason in blockers:
        require(db.execute(f"SELECT 1 FROM {predicate} LIMIT 1").fetchone() is None, reason)
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='intake_stopped_handbacks'").fetchone():
        for operation, admitted, reason in db.execute("SELECT operation_sha256,admitted,release_reason "
                                                      "FROM intake_stopped_handbacks JOIN intake_leases USING (lease)"):
            require(SHA.fullmatch(operation) and admitted == 1 and reason in REASONS)

    leases = {row["lease"]: dict(row) for row in db.execute("SELECT * FROM intake_leases")}
    takes = {row["take_attempt"]: row for row in leases.values()}
    retired = set()
    # The taken outcome and exact captured grant must match the original row.
    # On this schema that row's terminal/halted/closed bits are the correlated
    # close record: exact GET observations do not retain their raw receipt.
    for row in db.execute("SELECT a.*,v.level FROM intake_attempts a LEFT JOIN intake_take_levels v "
                          "ON a.id=v.attempt_id ORDER BY a.id"):
        require(row["id"] > 0)
        if row["recovered"]:
            require(row["kind"] == "beat" and row["outcome"] == "observed-renewal"
                    and row["lease"] in retired)
            continue
        outcome = decode(row["outcome"])
        require(isinstance(outcome, list) and bool(outcome) and row["reply_status"] is not None)
        if row["kind"] != "take":
            require(row["lease"] in retired)
            mutation(row, leases[row["lease"]], outcome)
            continue
        original = takes.pop(row["id"], None)
        if outcome[0] == "taken":
            require(original is not None and len(outcome) == 5 and row["reply_status"] == 200)
            _, token, gap, issued, expires = outcome
            require(type(issued) is int and type(expires) is int)
            body = obj(decode(row["reply_body"]))
            level = obj(obj(body["lease"])["terms"])["level"]
            require(level in ("solid", "warmup") and row["level"] in (None, level))
            require(grant(row["reply_body"], level)[:4] == (token, gap, issued, expires))
            require((original["lease"], original["gap"], original["issued_at"]) == (token, gap, issued)
                    and original["expires_at"] >= expires and token not in retired)
            require(original["release_reason"] is None or original["release_reason"] in REASONS)
            original["level"] = level
            retired.add(token)
        elif outcome[0] == "ended-grant-never-admitted":
            require(original is None)
            token = hard_end(row, outcome)
            require(token not in leases and token not in retired)
            retired.add(token)
        else:
            require(original is None and len(outcome) == 2 and type(outcome[1]) is int and outcome[1] >= 0)
            require((outcome[0], row["reply_status"]) in (("empty", 200), ("throttled", 429)))
            body = obj(decode(row["reply_body"]))
            require(body.get("gap") is None and body.get("lease") is None and body.get("granted", False) is False
                    and all(body.get(k, HANDLE) == HANDLE for k in ("handle", "owner", "owner_handle")))
    require(not takes)
    return retired, max(control["turn_at"], control["intake_at"])


def native_path(value):
    return ("\n" not in value and "\0" not in value and value.startswith("/")
            and all(part not in ("", ".", "..") for part in value[1:].split("/")))


def read_fences(path):
    # The Ops-supplied owner config is the evidence. None of the paths in
    # the config (router, STOP source, publisher) are consulted here.
    with private_file(path) as evidence:
        raw = evidence.read(65_537)
    require(len(raw) <= 65_536, "native owner configuration exceeds size limit")
    config = obj(decode(raw.decode("utf-8")))
    text_fields = ("router", "origin", "handle", "model", "proof_pin", "stop_source",
                   "authority", "publisher_config", "publisher_sha256")
    require(set(config) == {*text_fields, "initial_floor_ms", "legacy_fences"}
            and all(isinstance(config[key], str) for key in text_fields)
            and all(native_path(config[key]) for key in ("router", "stop_source", "publisher_config"))
            and re.fullmatch(r"[a-f0-9]{40}", config["proof_pin"])
            and SHA.fullmatch(config["publisher_sha256"])
            and 0 < len(config["model"].encode("utf-8")) <= 80
            and type(config["initial_floor_ms"]) is int and config["initial_floor_ms"] > 0,
            "invalid native owner configuration")
    require(config["origin"] in ("production", "https://pequalnp.com")
            and config["authority"] == "exclusive-reconciled" and config["handle"] == HANDLE,
            "incompatible native owner authority")
    fences = config["legacy_fences"]
    require(isinstance(fences, dict) and set(fences) == {"another", "leases", "publication_gaps"}
            and type(fences["another"]) is bool, "invalid native legacy fences")
    leases, gaps = fences["leases"], fences["publication_gaps"]
    require(isinstance(leases, list) and all(map(uuid_ok, leases)) and len(leases) == len(set(leases))
            and isinstance(gaps, list)
            and all(isinstance(gap, str) and len(gap) <= 160 and GAP.fullmatch(gap) for gap in gaps)
            and len(gaps) == len(set(gaps)), "invalid native legacy fence identities")
    return fences


def render(native, retired_authority, native_config):
    with private_file(retired_authority) as evidence:
        authority = obj(decode(evidence.read()))
    require(set(authority) == {"handle", "handoff", "retired", "not_before"} and authority["handle"] == HANDLE
            and isinstance(authority["handoff"], str) and bool(authority["handoff"].strip()),
            "invalid retired Omp authority")
    old_floor, old_retired = authority["not_before"], authority["retired"]
    require(type(old_floor) in (int, float) and 0 <= old_floor <= sys.float_info.max
            and isinstance(old_retired, list) and all(map(uuid_ok, old_retired))
            and len(old_retired) == len(set(old_retired)), "invalid retired Omp floor or fence")
    fences = read_fences(native_config)
    ended, milliseconds = read_native(native)
    floor = milliseconds / 1000
    numerator, denominator = floor.as_integer_ratio()
    if numerator * 1000 < milliseconds * denominator:
        floor = math.nextafter(floor, math.inf)
    authority["not_before"] = max(old_floor, floor)
    authority["retired"] = old_retired + sorted(ended.union(fences["leases"]).difference(old_retired))
    authority["legacy_fences"] = fences
    return json.dumps(authority, allow_nan=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Use only the private, checkpointed a43acf1 intake.sqlite3, archived retired Omp authority.json, "
        "and exact native owner config supplied by Ops; keep redirected output private. The candidate "
        "carries the native config's legacy fences but is not a lock, proof of exclusivity, or activation. "
        "Only Ops may launch a service. Ops must retain the original Omp ledger and unresolved quarantine "
        "and preserve any stronger old local pacing floor. Unsupported inputs: live or sidecar-bearing "
        "SQLite, other schemas (including eb7a734), unjournaled receipts, and the Omp ledger."))
    parser.add_argument("native_intake", type=Path, metavar="intake.sqlite3")
    parser.add_argument("retired_authority", type=Path, metavar="authority.json")
    parser.add_argument("--native-config", required=True, type=Path, metavar="PRIVATE_NATIVE_OWNER_CONFIG")
    args = parser.parse_args()
    try:
        candidate = render(args.native_intake, args.retired_authority, args.native_config)
    except Invalid as error:
        print(f"reverse authority: {error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print("reverse authority: unreadable or inconsistent private input", file=sys.stderr)
        return 1
    print(candidate)
    return 0


if __name__ == "__main__":
    sys.exit(main())
