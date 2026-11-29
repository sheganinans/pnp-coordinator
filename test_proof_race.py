"""Offline race journal tests; only the trusted kernel invocation is replaced."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from uuid import UUID

import desk
import lifecycle
import lifecycle_publish as publisher
import proof_race


NOW = 1_700_000_000.0
EXPIRY = NOW + 60
BASE = "a" * 40
PIN = "b" * 40
SOL = b"theorem sol : True := trivial\n"
OSS = "-- independently written π\r\ntheorem oss : True := trivial\n".encode()


def digest(source):
    return sha256(source).hexdigest()


def verdict(_work, job, stage, *, validation="pinned-kernel", bind=True):
    gap, path, blob = publisher._candidate(job)
    assignment = publisher._gap(job)
    ready = dict(base=job["base"], gap=gap, path=path, git_blob=blob, verifier=PIN, mode=assignment["kind"],
                 ready_at="2023-11-14T22:13:22+00:00", validation=validation,
                 statement_sha256=digest(assignment["statement"].encode()))
    if bind:
        attempt = "attempt.fixture"
        (stage / attempt / "tree").mkdir(parents=True)
        (stage / "publisher-ready.json").write_text(json.dumps(dict(attempt=attempt, ready=ready)))
    return ready


class ProofRace(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="proof-race-test.")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.ids = count(1)
        self.auth = dict(handle=desk.HANDLE, retired=[], not_before=0, handoff="offline race fixture")
        self.authority = self.work / "authority.json"
        self.authority.write_text(json.dumps(self.auth))
        self.authority.chmod(0o600)

    def prepare(self, *, enroll=True, kind="check", sharded=False, dispatched=True, armed=True):
        n = next(self.ids)
        gap = f"L-race-fixture-{n}"
        lease = str(UUID(int=n))
        stem = gap.replace("-", "_")
        run = self.work / "runs" / f"prepared-{n}"
        (run / "scratch").mkdir(parents=True)
        expiry = datetime.fromtimestamp(EXPIRY, timezone.utc).isoformat()
        receipt = {"gap": {"id": gap, "kind": kind, "file": f"lean/PEqualNP/Outside/{stem}.lean",
                           "module": f"PEqualNP.Outside.{stem}", "statement": "True", "imports": []},
                   "lease": {"id": lease, "expires_at": expiry}}
        if sharded:
            receipt["gap"]["shard_spec"] = "bounded enumeration"
            receipt.update(shard=0, shards=2)
        with desk.writer(self.work) as db, db:
            outcome = desk.apply_reply(db, {"action": "next"},
                                       desk.Reply(200, None, json.dumps(receipt).encode()), NOW, self.auth, NOW)
            self.assertEqual(outcome, (f"grant {gap}", 0))
            db.execute("UPDATE intake SET armed=?", (int(armed),))
        cap = lifecycle.issue(self.work, gap, lease, run, BASE, now=NOW)
        if dispatched:
            with desk._local_writer(self.work) as db:
                desk._ack_dispatch(db, gap, NOW, run=str(run))
        if enroll:
            self.assertEqual(proof_race.open_race(self.work, run, now=NOW),
                             dict(enrolled_at=NOW, winner=None, sol=None, oss=None))
        return run, lease, cap

    def submit(self, run, cap, source=SOL):
        (run / "scratch" / "proof.lean").write_bytes(source)
        return lifecycle.submit(self.work, cap, "proof.lean", digest(source), now=NOW)

    def freeze(self, run, source=OSS):
        (run / "race-oss" / "scratch" / "proof.lean").write_bytes(source)
        return proof_race.freeze_oss(self.work, run, "proof.lean", digest(source), now=NOW)

    def verify(self, run, arm="oss", source=OSS, *, clock=lambda: NOW):
        return proof_race.verify_candidate(self.work, run, arm, digest(source), clock=clock)

    def rows(self, statement, *args):
        with desk._journal(self.work / "desk") as db:
            return [tuple(row) for row in db.execute(statement, args)]

    def oss_check(self, status):
        candidate = status["oss"]
        assert candidate is not None
        check = candidate["check"]
        assert check is not None
        return check

    def test_ordinary_completion_does_not_initialize_race_tables(self):
        run, lease, cap = self.prepare(enroll=False)
        with lifecycle._reader(self.work) as db:
            self.assertFalse(proof_race.enabled(db, lease))
        status = self.submit(run, cap)
        self.assertEqual(status["phase"], "queued")
        self.assertNotIn("race", status)
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name LIKE 'proof_race_%'"), [])

    def test_only_exact_dispatched_unsharded_check_and_refute_can_enroll(self):
        for kind, sharded, dispatched in (("search", False, True), ("check", True, True), ("check", False, False)):
            with self.subTest(kind=kind, sharded=sharded, dispatched=dispatched):
                run, _, _ = self.prepare(enroll=False, kind=kind, sharded=sharded, dispatched=dispatched)
                with self.assertRaises(desk.DeskError):
                    proof_race.open_race(self.work, run, now=NOW)
                self.assertFalse((run / "race-oss").exists())
        run, _, cap = self.prepare(kind="refute", armed=False)
        self.assertEqual(proof_race.open_race(self.work, run, now=NOW + 1)["enrolled_at"], NOW)
        self.assertIsNone(lifecycle.inspect(self.work, cap, now=NOW)["race"]["sol"])
        self.assertEqual(self.rows("SELECT armed FROM intake"), [(0,)])
        self.assertEqual(self.rows("SELECT * FROM request"), [])

    def test_oss_snapshot_rejects_links_and_keeps_exact_hashed_bytes(self):
        run, lease, _ = self.prepare()
        scratch = run / "race-oss" / "scratch"
        sol_path = run / "scratch" / "proof.lean"
        sol_path.write_bytes(SOL)
        candidate = scratch / "proof.lean"
        for make_link in (lambda: candidate.symlink_to(sol_path), lambda: os.link(sol_path, candidate)):
            make_link()
            with self.assertRaises(desk.DeskError):
                proof_race.freeze_oss(self.work, run, candidate.name, digest(SOL), now=NOW)
            candidate.unlink()
        scratch.rmdir()
        scratch.symlink_to(sol_path.parent, target_is_directory=True)
        with self.assertRaises(desk.DeskError):
            proof_race.freeze_oss(self.work, run, candidate.name, digest(SOL), now=NOW)
        scratch.unlink()
        scratch.mkdir(mode=0o700)
        candidate.write_bytes(OSS)
        with self.assertRaises(desk.DeskError):
            proof_race.freeze_oss(self.work, run, candidate.name, digest(SOL), now=NOW)
        self.freeze(run)
        with self.assertRaises(desk.DeskError):
            self.freeze(run, SOL)
        self.assertEqual(self.rows("SELECT sha256,source FROM proof_race_candidate WHERE lease=?", lease),
                         [(digest(OSS), OSS)])

    def test_simultaneous_kernel_passes_select_exactly_one_stage_and_source(self):
        run, lease, cap = self.prepare()
        self.assertEqual(self.submit(run, cap)["phase"], "working")
        self.freeze(run)
        (run / "race-oss" / "scratch" / "proof.lean").write_bytes(b"the scratch changed")
        (run / "scratch" / "proof.lean").unlink()
        both = Barrier(2, timeout=8)
        stages = {}

        def check(work, job, stage):
            stages[job["source_sha"]] = stage
            self.assertIn(job["source"], (SOL, OSS))
            both.wait()
            return verdict(work, job, stage)

        sol_clock = iter((NOW + 1, NOW + 5, NOW + 5)).__next__
        oss_clock = iter((NOW + 2, NOW + 11, NOW + 11)).__next__
        with patch.object(publisher, "verify_kernel", side_effect=check) as call, ThreadPoolExecutor(2) as pool:
            sol = pool.submit(self.verify, run, "sol", SOL, clock=sol_clock)
            oss = pool.submit(self.verify, run, "oss", OSS, clock=oss_clock)
            results = (sol.result(12), oss.result(12))
            self.assertEqual(call.call_count, 2)
        winner = results[0]["winner"]
        self.assertIn(winner, ("sol", "oss"))
        self.assertEqual(results[1]["winner"], winner)
        by_finish = self.rows("""SELECT arm,state,started_at,finished_at,kernel_verified FROM proof_race_attempt
                                 WHERE lease=? ORDER BY arm""", lease)
        self.assertEqual(by_finish, [("oss", "won" if winner == "oss" else "lost", NOW + 2, NOW + 11, 1),
                                     ("sol", "won" if winner == "sol" else "lost", NOW + 1, NOW + 5, 1)])
        selected, = lifecycle.jobs(self.work, now=NOW)
        source = SOL if winner == "sol" else OSS
        self.assertEqual((selected["phase"], selected["revision"], selected["source"], selected["source_sha"],
                          selected["ready"]["validation"]), ("ready", 1, source, digest(source), "pinned-kernel"))
        stage = proof_race.winner_stage(self.work, selected)
        assert stage is not None
        self.assertEqual(stage, stages[digest(source)])
        self.assertEqual(stage.parent, self.work / "verify" / "proof-race")
        self.assertNotEqual(stages[digest(SOL)], stages[digest(OSS)])
        self.assertIsNone(proof_race.winner_stage(self.work, {**selected, "revision": 2}))
        self.assertIsNone(proof_race.winner_stage(self.work, {**selected, "source_sha": "0" * 64}))
        self.assertEqual(self.rows("SELECT * FROM request"), [])

    def test_sol_submission_and_closeout_do_not_wait_for_blocked_oss(self):
        run, lease, cap = self.prepare()
        self.freeze(run)
        entered, release = Event(), Event()

        def blocked(work, job, stage):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Sol's completion writer waited on the verifier")
            return verdict(work, job, stage)

        with patch.object(publisher, "verify_kernel", side_effect=blocked), ThreadPoolExecutor(2) as pool:
            checking = pool.submit(self.verify, run)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(lifecycle.jobs(self.work, now=NOW), [])
                status = pool.submit(self.submit, run, cap).result(3)
                self.assertEqual(status["phase"], "working")
                self.assertEqual(status["race"]["sol"]["sha256"], digest(SOL))
                self.assertNotIn("oss", status["race"])
                closeout = pool.submit(lifecycle.finish, self.work, cap, "missing_lemma", "unresolved", NOW)
                self.assertEqual(closeout.result(3)["release"], "queued")
                self.assertFalse(checking.done())
            finally:
                release.set()
            result = checking.result(5)
        self.assertIsNone(result["winner"])
        check = self.oss_check(result)
        self.assertEqual(check["state"], "ineligible")
        self.assertTrue(check["kernel_verified"])
        self.assertEqual(self.rows("SELECT reason FROM release_queue WHERE lease=?", lease), [("missing_lemma",)])
        self.assertEqual(self.rows("SELECT phase,source,ready FROM lead_job WHERE lease=?", lease),
                         [("release", None, None)])

    def test_reject_fault_timeout_and_invalid_readiness_do_not_pollute_sol(self):
        def build_only(*args):
            return verdict(*args, validation="pinned-build")

        def no_selection(*args):
            return verdict(*args, bind=False)

        cases = (("rejected", publisher.Rejected("not a proof")),
                 ("fault", OSError("private environment detail")),
                 ("timed_out", publisher.CheckTimedOut("deadline")),
                 ("fault", build_only), ("fault", no_selection))
        for wanted, side_effect in cases:
            with self.subTest(verifier=side_effect):
                run, lease, cap = self.prepare()
                self.submit(run, cap)
                self.freeze(run)
                with patch.object(publisher, "verify_kernel", side_effect=side_effect):
                    result = self.verify(run)
                self.assertIsNone(result["winner"])
                check = self.oss_check(result)
                self.assertEqual(check["state"], wanted)
                self.assertFalse(check["kernel_verified"])
                status = lifecycle.inspect(self.work, cap, now=NOW)
                self.assertEqual((status["phase"], status["message"], status["release"]), ("working", None, None))
                self.assertNotIn("oss", status["race"])
                self.assertIsNone(status["race"]["sol"]["check"])
                self.assertEqual(self.rows("SELECT revision,source,ready FROM lead_job WHERE lease=?", lease),
                                 [(0, None, None)])
        self.assertEqual(self.rows("SELECT * FROM release_queue"), [])

    def test_sol_can_repair_a_rejected_candidate_without_replacing_its_bytes(self):
        run, lease, cap = self.prepare()
        revised = SOL + b"\n-- corrected\n"
        self.submit(run, cap)
        with patch.object(publisher, "verify_kernel", side_effect=publisher.Rejected("old proof")):
            self.assertEqual(self.verify(run, "sol", SOL)["sol"]["check"]["state"], "rejected")
        status = self.submit(run, cap, revised)
        self.assertEqual(status["race"]["sol"]["sha256"], digest(revised))
        self.assertIsNone(status["race"]["sol"]["check"])
        with patch.object(publisher, "verify_kernel", side_effect=verdict):
            self.assertEqual(self.verify(run, "sol", revised)["winner"], "sol")
        self.assertCountEqual(self.rows("SELECT source FROM proof_race_candidate WHERE lease=?", lease),
                              [(SOL,), (revised,)])
        self.assertCountEqual(self.rows("SELECT sha256,state FROM proof_race_attempt WHERE lease=?", lease),
                              [(digest(SOL), "rejected"), (digest(revised), "won")])

    def test_late_pass_on_stop_or_expiry_is_retained_not_promoted(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                run, lease, _ = self.prepare()
                self.freeze(run)

                def check(work, job, stage):
                    if stop:
                        with desk._local_writer(work) as db:
                            desk._latch_stop(db, PIN)
                    return verdict(work, job, stage)

                times = (NOW, NOW + 3, NOW + 3) if stop else (NOW, EXPIRY - 1, EXPIRY)
                with patch.object(publisher, "verify_kernel", side_effect=check):
                    result = self.verify(run, clock=iter(times).__next__)
                self.assertIsNone(result["winner"])
                outcome = self.oss_check(result)
                self.assertTrue(outcome["kernel_verified"])
                self.assertEqual(outcome["state"], "stopped" if stop else "ineligible")
                self.assertEqual(self.rows("SELECT phase,ready FROM lead_job WHERE lease=?", lease), [("working", None)])
        self.assertEqual(self.rows("SELECT * FROM release_queue"), [])

    def test_live_publication_gates_are_rechecked_under_arbitration(self):
        gates = {
            "disarm": ("UPDATE intake SET armed=0", lambda _job: ()),
            "withdraw": ("INSERT INTO retired(id) VALUES(?)", lambda job: (job["lease"],)),
            "pending beat": ("INSERT INTO request(id,action,lease,sent,floor) VALUES(?,'beat',?,?,?)",
                             lambda job: (job["lease"], job["lease"], NOW, NOW)),
            "release queue": ("INSERT INTO release_queue(lease,reason,queued) VALUES(?,'other',?)",
                              lambda job: (job["lease"], NOW)),
            "pending release": ("INSERT INTO request(id,action,lease,sent,floor) VALUES(?,'release',?,?,?)",
                                lambda job: (job["lease"], job["lease"], NOW, NOW)),
            "base change": ("UPDATE lead_job SET base=? WHERE lease=?", lambda job: (PIN, job["lease"])),
            "remote reservation": ("UPDATE lead_job SET phase='push_pending',commit_sha=? WHERE lease=?",
                                   lambda job: (PIN, job["lease"])),
            "grant change": ("UPDATE lease SET receipt=? WHERE id=?",
                             lambda job: (job["receipt"].replace(b'\"check\"', b'\"search\"'), job["lease"])),
            "standby": (None, lambda _job: ()),
        }
        for name, (sql, params) in gates.items():
            with self.subTest(gate=name):
                run, lease, _ = self.prepare()
                self.freeze(run)

                def check(work, job, stage):
                    if sql is None:
                        self.authority.unlink()
                    else:
                        with desk._local_writer(work) as db:
                            db.execute(sql, params(job))
                    return verdict(work, job, stage)

                with patch.object(publisher, "verify_kernel", side_effect=check):
                    status = self.verify(run)
                self.assertIsNone(status["winner"])
                outcome = self.oss_check(status)
                self.assertEqual(outcome["state"], "ineligible")
                self.assertTrue(outcome["kernel_verified"])
                self.assertEqual(self.rows("SELECT revision,source,ready FROM lead_job WHERE lease=?", lease),
                                 [(0, None, None)])
                with desk._local_writer(self.work) as db:
                    db.execute("UPDATE lease SET closed='gone' WHERE id=?", (lease,))

    def test_uncertain_verifier_reservation_is_never_replayed(self):
        run, lease, cap = self.prepare()
        self.submit(run, cap)
        with patch.object(publisher, "verify_kernel", side_effect=KeyboardInterrupt) as checker:
            with self.assertRaises(KeyboardInterrupt):
                self.verify(run, "sol", SOL)
            with self.assertRaisesRegex(desk.DeskError, "cannot be replayed"):
                self.verify(run, "sol", SOL)
            self.assertEqual(checker.call_count, 1)
        check = lifecycle.inspect(self.work, cap, now=NOW)["race"]["sol"]["check"]
        self.assertEqual((check["state"], check["finished_at"]), ("running", None))
        self.assertEqual(self.rows("SELECT id,sha256 FROM proof_race_attempt WHERE lease=?", lease),
                         [(check["id"], digest(SOL))])

    def test_remote_reservation_cannot_be_superseded_or_rechecked(self):
        run, lease, cap = self.prepare()
        self.submit(run, cap)
        self.freeze(run)
        with patch.object(publisher, "verify_kernel", side_effect=verdict) as check:
            self.assertEqual(self.verify(run, "sol", SOL)["winner"], "sol")
            winner, = lifecycle.jobs(self.work, now=NOW)
            self.assertTrue(lifecycle.transition(self.work, winner, "push_pending", commit_sha=PIN, now=NOW))
            with self.assertRaises(desk.DeskError):
                self.verify(run)
            with self.assertRaises(desk.DeskError):
                self.verify(run, "sol", SOL)
            with self.assertRaises(desk.DeskError):
                self.freeze(run, OSS + b"-- superseding attempt")
            with self.assertRaises(desk.DeskError):
                self.submit(run, cap, OSS)
            with self.assertRaises(desk.DeskError):
                lifecycle.retry_check(self.work, run, winner["revision"], now=NOW)
            self.assertEqual(check.call_count, 1)
        self.assertEqual(self.rows("SELECT phase,source_sha,commit_sha FROM lead_job WHERE lease=?", lease),
                         [("push_pending", digest(SOL), PIN)])
        self.assertEqual(self.rows("SELECT arm,sha256,state FROM proof_race_attempt WHERE lease=?", lease),
                         [("sol", digest(SOL), "won")])
