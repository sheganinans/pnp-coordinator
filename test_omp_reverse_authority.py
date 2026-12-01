import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).parent / "ops" / "omp-reverse-authority.py"
HANDLE = "sheganinans"
OLD = "00000000-0000-0000-0000-000000000001"
TAKEN = "00000000-0000-0000-0000-000000000002"
HARD = "00000000-0000-0000-0000-000000000003"
FENCED = "deadbeef-0000-0000-0000-000000000004"
GAP = "L-meta-one"
ISSUED = "1970-01-01T00:00:01Z"
EXPIRES = "1970-01-01T00:00:10Z"

# Verbatim DDL of the a43acf1 owner-equivalent journal; the lazy stopped
# handback DDL is exercised separately below. No owner or desk runs here.
SCHEMA = """
CREATE TABLE intake_control (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  version INTEGER NOT NULL CHECK(version=1),
  armed INTEGER NOT NULL DEFAULT 0 CHECK(armed IN(0,1)),
  stopped INTEGER NOT NULL DEFAULT 0 CHECK(stopped IN(0,1)),
  turn_at INTEGER NOT NULL CHECK(turn_at>=0),
  intake_at INTEGER NOT NULL DEFAULT 0 CHECK(intake_at>=0),
  CHECK(stopped=0 OR armed=0)
) STRICT;
CREATE TABLE intake_leases (
  lease TEXT PRIMARY KEY NOT NULL,
  gap TEXT NOT NULL,
  take_attempt INTEGER NOT NULL UNIQUE REFERENCES intake_attempts(id),
  issued_at INTEGER NOT NULL CHECK(issued_at>=0),
  expires_at INTEGER NOT NULL CHECK(expires_at>issued_at),
  last_beat INTEGER CHECK(last_beat>=0),
  admitted INTEGER NOT NULL DEFAULT 0 CHECK(admitted IN(0,1)),
  terminal INTEGER NOT NULL DEFAULT 0 CHECK(terminal IN(0,1)),
  halted INTEGER NOT NULL DEFAULT 0 CHECK(halted IN(0,1)),
  closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN(0,1)),
  release_reason TEXT,
  CHECK(closed=0 OR (terminal=1 AND halted=1))
) STRICT;
CREATE TABLE intake_attempts (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  lease TEXT REFERENCES intake_leases(lease),
  another INTEGER CHECK(another IN(0,1)),
  reason TEXT,
  sent INTEGER NOT NULL CHECK(sent>=0),
  reply_status INTEGER CHECK(reply_status BETWEEN 100 AND 599),
  reply_body TEXT,
  received INTEGER CHECK(received>=0),
  retry_ms INTEGER CHECK(retry_ms>=0),
  outcome TEXT,
  recovered INTEGER NOT NULL DEFAULT 0 CHECK(recovered IN(0,1)),
  CHECK((kind='take' AND lease IS NULL AND another IS NOT NULL AND reason IS NULL)
     OR (kind='beat' AND lease IS NOT NULL AND another IS NULL AND reason IS NULL)
     OR (kind='release' AND lease IS NOT NULL AND another IS NULL AND reason IS NOT NULL)),
  CHECK((reply_status IS NULL AND reply_body IS NULL AND received IS NULL AND retry_ms IS NULL)
     OR (reply_status IS NOT NULL AND reply_body IS NOT NULL AND received IS NOT NULL)),
  CHECK(recovered=0 OR (kind='beat' AND outcome IS NOT NULL)),
  CHECK(outcome IS NULL OR reply_status IS NOT NULL OR recovered=1)
) STRICT;
CREATE UNIQUE INDEX intake_one_lease_mutation ON intake_attempts(lease)
  WHERE outcome IS NULL AND lease IS NOT NULL;
CREATE INDEX intake_open_attempts ON intake_attempts(id) WHERE outcome IS NULL;
CREATE INDEX intake_open_leases ON intake_leases(closed) WHERE closed=0;
CREATE TABLE IF NOT EXISTS intake_take_levels (
  attempt_id INTEGER PRIMARY KEY REFERENCES intake_attempts(id),
  level TEXT NOT NULL CHECK(level IN ('solid','warmup'))
) STRICT;
CREATE TABLE IF NOT EXISTS intake_publication (
  lease TEXT PRIMARY KEY NOT NULL,
  gap TEXT NOT NULL,
  pin TEXT NOT NULL,
  candidate_path TEXT NOT NULL,
  digest TEXT NOT NULL,
  binding TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  blob_sha TEXT NOT NULL,
  phase TEXT NOT NULL CHECK(phase IN ('push','fork','pull','confirmed')),
  pr_number INTEGER CHECK(pr_number > 0),
  CHECK(pr_number IS NULL OR phase IN ('pull','confirmed')),
  CHECK(phase != 'confirmed' OR pr_number IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS intake_publication_outstanding
  ON intake_publication(gap) WHERE phase != 'confirmed';
CREATE TABLE IF NOT EXISTS intake_repairs (
 id INTEGER PRIMARY KEY,
 pr INTEGER NOT NULL CHECK(pr>0),
 checker_run INTEGER NOT NULL CHECK(checker_run>0),
 lease TEXT NOT NULL REFERENCES intake_leases(lease),
 gap TEXT NOT NULL,
 old_head TEXT NOT NULL,
 old_blob TEXT NOT NULL,
 source TEXT NOT NULL,
 digest TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN('queued','checking','checked','push','confirmed','failed')),
 frozen TEXT,
 new_head TEXT,
 new_blob TEXT,
 failure TEXT,
 UNIQUE(pr,checker_run,old_head,digest),
 CHECK(phase NOT IN('checked','push','confirmed') OR frozen IS NOT NULL),
 CHECK((phase IN('push','confirmed'))=(new_head IS NOT NULL AND new_blob IS NOT NULL)),
 CHECK((phase='failed')=(failure IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS intake_one_repair
 ON intake_repairs((1)) WHERE phase IN('queued','checking','checked','push');
CREATE INDEX IF NOT EXISTS intake_repair_history ON intake_repairs(pr,id);
"""


def receipt(token, level):
    return {"gap": {"id": GAP, "file": "lean/PEqualNP/Outside/L_meta_one.lean",
                    "module": "PEqualNP.Outside.L_meta_one", "statement": "True", "imports": [],
                    "kind": "prove", "level": level},
            "lease": {"id": token, "expires_at": EXPIRES,
                      "terms": {"issued_at": ISSUED, "kind": "prove", "level": level,
                                "points": 10, "reductions_open": False}}}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class ReverseAuthorityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.native = self.root / "intake.sqlite3"
        self.config = self.root / "native-owner.json"
        self.authority = self.root / "authority.json"
        self.native.touch(mode=0o600)
        self.authority.touch(mode=0o600)
        self.config.touch(mode=0o600)
        self.old = {"handle": HANDLE, "not_before": 12.5, "handoff": "retired exact Omp", "retired": [OLD, TAKEN]}
        self.authority.write_text(json.dumps(self.old))
        self.fences = {"another": True, "leases": [FENCED, OLD], "publication_gaps": ["L-zeta-two", GAP]}
        self.owner = {"router": "/fixture/router", "origin": "production", "handle": HANDLE,
                      "model": "fixture", "proof_pin": "a" * 40, "stop_source": "/fixture/stop",
                      "initial_floor_ms": 99_000, "authority": "exclusive-reconciled",
                      "publisher_config": "/fixture/publisher.json", "publisher_sha256": "b" * 64,
                      "legacy_fences": self.fences}
        self.config.write_text(json.dumps(self.owner))
        db = sqlite3.connect(self.native)
        try:
            with db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(SCHEMA)
                db.execute("INSERT INTO intake_control VALUES(1,1,0,0,10000,17000)")
                db.execute("INSERT INTO intake_attempts(id,kind,another,sent,reply_status,reply_body,received,outcome) "
                           "VALUES(1,'take',0,1500,200,?,1600,?)",
                           (json.dumps(receipt(TAKEN, "solid")), json.dumps(["taken", TAKEN, GAP, 1000, 10000])))
                db.execute("INSERT INTO intake_take_levels VALUES(1,'solid')")
                db.execute("INSERT INTO intake_leases(lease,gap,take_attempt,issued_at,expires_at,admitted,terminal,"
                           "halted,closed,release_reason) VALUES(?,?,1,1000,10000,1,1,1,1,'other')", (TAKEN, GAP))
                db.execute("INSERT INTO intake_attempts(id,kind,lease,reason,sent,reply_status,reply_body,received,outcome) "
                           "VALUES(2,'release',?,'other',1900,200,?,2000,'[\"ended\"]')",
                           (TAKEN, json.dumps({"released": GAP, "reason": "other"})))
        finally:
            db.close()

    def sql(self, statement, parameters=()):
        db = sqlite3.connect(self.native)
        try:
            with db:
                db.execute(statement, parameters)
        finally:
            db.close()

    def hard(self, alteration=None):
        captured = receipt(HARD, "hard")
        terminal = {"lease": HARD, "gap": GAP, "handle": HANDLE, "live": False, "issued_at": ISSUED,
                    "terms": captured["lease"]["terms"]}
        raw, ended = json.dumps(captured), json.dumps(terminal)
        outcome = ["ended-grant-never-admitted", HARD, digest(raw), "a" * 64, "b" * 64, 200, 5000,
                   digest(ended), ended]
        if alteration:
            alteration(outcome)
        self.sql("INSERT INTO intake_attempts(id,kind,another,sent,reply_status,reply_body,received,outcome) "
                 "VALUES(3,'take',0,3000,200,?,4000,?)", (raw, json.dumps(outcome)))

    def invoke(self, *, include_config=True):
        names = sorted(self.root.iterdir())
        before = {path: path.read_bytes() for path in names}
        args = [sys.executable, str(TOOL), str(self.native), str(self.authority)]
        if include_config:
            args.extend(("--native-config", str(self.config)))
        result = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(sorted(self.root.iterdir()), names)
        self.assertEqual({path: path.read_bytes() for path in names}, before)
        return result

    def rejects(self, reason):
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(reason, result.stderr)
        for private in (OLD, TAKEN, HARD, FENCED, GAP, self.old["handoff"], str(self.root)):
            self.assertNotIn(private, result.stderr)

    def test_unions_original_and_persisted_quarantine_in_private_candidate(self):
        self.old["retired"] = [OLD]
        self.authority.write_text(json.dumps(self.old))
        self.hard()
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {
            **self.old, "not_before": 17, "retired": [OLD, TAKEN, HARD, FENCED], "legacy_fences": self.fences,
        })

    def test_preserves_older_fence_and_higher_original_floor(self):
        self.old["not_before"] = 30
        self.authority.write_text(json.dumps(self.old))
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {
            **self.old, "retired": [OLD, TAKEN, FENCED], "legacy_fences": self.fences,
        })

    def test_preserves_explicit_disabled_another_and_empty_lists(self):
        fences = {"another": False, "leases": [], "publication_gaps": []}
        self.config.write_text(json.dumps({**self.owner, "origin": "https://pequalnp.com", "legacy_fences": fences}))
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {**self.old, "not_before": 17, "legacy_fences": fences})

    def test_requires_native_config_argument(self):
        result = self.invoke(include_config=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("--native-config", result.stderr)

    def test_refuses_using_candidate_as_archived_authority(self):
        self.authority.write_text(json.dumps({**self.old, "legacy_fences": self.fences}))
        self.rejects("invalid retired Omp authority")

    def test_refuses_incompatible_native_authority(self):
        for change in ({"origin": "https://localhost:443"}, {"authority": "fixture"}, {"handle": "other-holder"}):
            with self.subTest(change=change):
                self.config.write_text(json.dumps({**self.owner, **change}))
                self.rejects("incompatible native owner authority")

    def test_refuses_missing_or_malformed_native_schema(self):
        for field in ("router", "legacy_fences"):
            with self.subTest(missing=field):
                self.config.write_text(json.dumps({key: value for key, value in self.owner.items() if key != field}))
                self.rejects("invalid native owner configuration")
        for change in ({"initial_floor_ms": True}, {"initial_floor_ms": 0},
                       {"proof_pin": "bogus"}, {"router": "/fixture/../router"}, {"proof_pin": 17}):
            with self.subTest(change=change):
                self.config.write_text(json.dumps({**self.owner, **change}))
                self.rejects("invalid native owner configuration")

    def test_refuses_malformed_legacy_fence_shape(self):
        for fences in (None, [], {"another": False, "leases": []},
                       {**self.fences, "another": 1}, {**self.fences, "extra": []}):
            with self.subTest(fences=fences):
                self.config.write_text(json.dumps({**self.owner, "legacy_fences": fences}))
                self.rejects("invalid native legacy fences")

    def test_refuses_malformed_or_duplicate_fence_identities(self):
        for change in ({"leases": "any"}, {"leases": [FENCED.upper()]}, {"leases": [FENCED, FENCED]},
                       {"leases": [{}]}, {"publication_gaps": None}, {"publication_gaps": ["L-meta-*"]},
                       {"publication_gaps": ["L-" + "a" * 157 + "-z"]}, {"publication_gaps": [GAP, GAP]}):
            with self.subTest(change=change):
                self.config.write_text(json.dumps({**self.owner, "legacy_fences": {**self.fences, **change}}))
                self.rejects("invalid native legacy fence identities")

    def test_refuses_duplicate_fence_fields_and_nonprivate_config(self):
        raw = json.dumps(self.owner)
        self.config.write_text(raw.replace('"another": true', '"another": false, "another": true'))
        self.rejects("duplicate JSON field")
        self.config.write_text(raw)
        self.config.chmod(0o644)
        self.rejects("owner-only")

    def test_refuses_symlink_to_native_config(self):
        target = self.config.with_name("target.json")
        self.config.rename(target)
        self.config.symlink_to(target)
        self.rejects("unreadable or inconsistent private input")

    def test_fenced_lease_does_not_make_an_unknown_native_outcome_settled(self):
        self.sql("UPDATE intake_attempts SET outcome=? WHERE id=1", (json.dumps(["unknown", FENCED]),))
        self.rejects("inconsistent native evidence")

    def test_transport_floor_dominates_without_rounding_down(self):
        milliseconds = (1 << 63) - 1
        self.sql("UPDATE intake_control SET turn_at=?", (milliseconds,))
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        numerator, denominator = json.loads(result.stdout)["not_before"].as_integer_ratio()
        self.assertGreaterEqual(numerator * 1000, milliseconds * denominator)

    def test_persisted_correlated_exact_get_close_without_separate_attempt(self):
        self.sql("DELETE FROM intake_attempts WHERE id=2")
        self.sql("UPDATE intake_leases SET release_reason=NULL")
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["retired"], [OLD, TAKEN, FENCED])

    def test_accepts_lazy_stopped_handback_table_with_correlated_receipt(self):
        self.sql("CREATE TABLE IF NOT EXISTS intake_stopped_handbacks ( "
                 "lease TEXT PRIMARY KEY REFERENCES intake_leases(lease), "
                 "operation_sha256 TEXT NOT NULL ) STRICT")
        self.sql("INSERT INTO intake_stopped_handbacks VALUES(?,?)", (TAKEN, "f" * 64))
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_refuses_armed(self):
        self.sql("UPDATE intake_control SET armed=1")
        self.rejects("armed")

    def test_refuses_pending_release_even_if_all_originals_closed(self):
        self.sql("UPDATE intake_attempts SET outcome=NULL WHERE id=2")
        self.rejects("pending native desk effect")

    def test_refuses_held_or_unfinished_original(self):
        self.sql("UPDATE intake_leases SET closed=0,halted=0")
        self.rejects("held or unfinished")

    def test_refuses_unfinished_publication(self):
        self.sql("INSERT INTO intake_publication VALUES(?,?,'p','path','d','b','c','s','fork',NULL)", (TAKEN, GAP))
        self.rejects("pending native publication")

    def test_refuses_unfinished_repair(self):
        self.sql("INSERT INTO intake_publication VALUES(?,?,'p','path','d','b','c','s','confirmed',1)", (TAKEN, GAP))
        self.sql("INSERT INTO intake_repairs VALUES(1,1,1,?,?,'h','b','s','d','queued',NULL,NULL,NULL,NULL)", (TAKEN, GAP))
        self.rejects("pending native repair")

    def test_refuses_mismatched_taken_or_close_receipts(self):
        self.sql("UPDATE intake_attempts SET reply_body=json_set(reply_body,'$.lease.id',?) WHERE id=1", (OLD,))
        self.rejects("inconsistent native evidence")
        self.sql("UPDATE intake_attempts SET reply_body=json_set(reply_body,'$.lease.id',?) WHERE id=1", (TAKEN,))
        self.sql("UPDATE intake_attempts SET reply_body=json_set(reply_body,'$.lease_id',?) WHERE id=2", (OLD,))
        self.rejects("inconsistent native evidence")

    def test_refuses_mismatched_hard_quarantine_digest(self):
        self.hard(lambda outcome: outcome.__setitem__(7, "0" * 64))
        self.rejects("inconsistent native evidence")

    def test_refuses_unrecognized_native_schema_and_uncheckpointed_sidecar(self):
        sidecar = self.root / "intake.sqlite3-wal"
        sidecar.touch(mode=0o600)
        self.rejects("sidecar present")
        sidecar.unlink()
        self.sql("CREATE TABLE intake_file_refusals(lease TEXT)")
        self.rejects("unsupported native schema")

    def test_refuses_non_uuid_or_nonprivate_old_fence(self):
        self.old["retired"] = ["unknown-scope"]
        self.authority.write_text(json.dumps(self.old))
        self.rejects("invalid retired Omp floor or fence")
        self.authority.chmod(0o644)
        self.rejects("owner-only")


if __name__ == "__main__":
    unittest.main()
