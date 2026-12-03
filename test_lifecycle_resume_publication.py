"""Offline recovery of a checked publication through the private lifecycle journal."""
from argparse import Namespace
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import desk
import lifecycle
import lifecycle_publish as publisher
import lifecycle_runner


NOW = 1_700_000_000.0
GAP = "L-meta-42"
LEASE = "00000000-0000-0000-0000-000000000042"
BASE = "a" * 40
COMMIT = "b" * 40
MODULE = "PEqualNP.Outside.L_meta_42"
PATH = "lean/PEqualNP/Outside/L_meta_42.lean"
SOURCE = b"theorem fixture : True := trivial\n"
DIGEST = hashlib.sha256(SOURCE).hexdigest()
MESSAGE = "Publication infrastructure or local state failed."


def expiry(delta):
    return datetime.fromtimestamp(NOW + delta, timezone.utc).isoformat()


class ResumePublication(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        accepted = patch.object(desk.upstream, "accepted", return_value=None)
        self.accepted = accepted.start()
        self.addCleanup(accepted.stop)
        self.auth: dict[str, object] = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff="offline resume fixture")
        self.write_authority()
        receipt = json.dumps({
            "gap": dict(id=GAP, file=PATH, module=MODULE, statement="True", imports=[], kind="check", level="solid"),
            "lease": dict(id=LEASE, expires_at=expiry(3600)),
        }).encode()
        with desk.writer(self.work) as db, db:
            self.assertEqual(desk.apply_reply(db, {"action": "next"}, desk.Reply(200, None, receipt),
                                              NOW, self.auth, NOW), (f"grant {GAP}", 0))
        self.run_dir = self.work / "runs" / "prepared"
        scratch = self.run_dir / "scratch"
        scratch.mkdir(parents=True)
        capability = lifecycle.issue(self.work, GAP, LEASE, self.run_dir, BASE, now=NOW)
        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, GAP, NOW, run=str(self.run_dir))
        candidate = scratch / "proof.lean"
        candidate.write_bytes(SOURCE)
        lifecycle.submit(self.work, capability, candidate.name, DIGEST, now=NOW)
        candidate.unlink()  # Recovery uses the journal snapshot, not the worker's scratch.
        self.ready = dict(base=BASE, gap=GAP, mode="check", path=PATH, verifier=BASE, ready_at=expiry(0),
                          git_blob=hashlib.sha1(b"blob %d\0" % len(SOURCE) + SOURCE).hexdigest(),
                          statement_sha256=hashlib.sha256(b"True").hexdigest(), validation="pinned-build")
        self.transition("checking")
        self.transition("ready", ready=self.ready)

    def write_authority(self):
        path = self.work / "authority.json"
        path.write_text(json.dumps(self.auth))
        path.chmod(0o600)

    def transition(self, phase, **fields):
        job, = lifecycle.jobs(self.work, now=NOW)
        self.assertTrue(lifecycle.transition(self.work, job, phase, now=NOW, **fields))

    def row(self):
        with desk._journal(self.work / "desk") as db:
            return dict(db.execute("SELECT * FROM lead_job").fetchone())

    def resume(self, revision=1, sha256=DIGEST, *, run=None):
        return lifecycle.resume_publication(self.work, self.run_dir if run is None else run, revision, sha256, now=NOW + 30)

    def assert_refused(self, message, *, error: type[BaseException] = desk.DeskError, **kwargs):
        before = self.row()
        with self.assertRaisesRegex(error, message):
            self.resume(**kwargs)
        self.assertEqual(self.row(), before)

    def test_saved_beat_must_be_reconciled_then_resume_preserves_checked_revision(self):
        self.transition("blocked", message=MESSAGE)
        request = "captured-beat"
        body = json.dumps({"lease": dict(id=LEASE, expires_at=expiry(7200))}).encode()
        with desk._local_writer(self.work) as db:
            db.execute("INSERT INTO request(id,action,gap,lease,sent,floor,received,status,body)"
                       " VALUES(?,'beat',?,?,?,?,?,200,?)", (request, GAP, LEASE, NOW, NOW, NOW, body))
        self.assert_refused("reconcile the same-generation desk request")
        with desk.writer(self.work) as db:
            args = Namespace(request=request, evidence=None, board=None)
            result = desk.recover(db, args, self.auth, NOW + 10, work=self.work)
        self.assertEqual(result, (0, f"renewed {GAP} until {NOW + 7200:.0f}"))
        before = self.row()
        result = self.resume()
        self.assertEqual((result["phase"], result["revision"], result["message"]), ("ready", 1, None))
        self.assertEqual(self.row(), dict(before, phase="ready", message=None))
        job, = lifecycle.jobs(self.work, now=NOW + 30)
        self.assertEqual((job["ready"], job["source"], job["source_sha"]), (self.ready, SOURCE, DIGEST))
        self.assert_refused("expected the exact blocked run")

    def test_refuses_wrong_run_revision_and_digest(self):
        self.transition("blocked", message=MESSAGE)
        self.assert_refused("exact blocked run", run=self.run_dir.with_name("different"))
        self.assert_refused("exact blocked run", revision=2)
        self.assert_refused("exact blocked run", sha256="0" * 64)

    def test_refuses_mismatched_readiness_and_frozen_bytes(self):
        self.transition("blocked", ready=dict(self.ready, base=COMMIT), message=MESSAGE)
        self.assert_refused("readiness does not match")
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE lead_job SET ready=?,source=? WHERE lease=?", (json.dumps(self.ready), b"changed", LEASE))
        self.assert_refused("readiness does not match")

    def test_refuses_observed_and_latched_stop(self):
        self.transition("blocked", message=MESSAGE)
        self.accepted.return_value = desk.upstream.Accepted(COMMIT, True)
        self.assert_refused("STOP", error=desk._UpstreamStopped)
        self.accepted.return_value = None
        self.assert_refused("STOP", error=desk._UpstreamStopped)

    def test_refuses_remote_reservation_and_retains_its_identity(self):
        self.transition("push_pending", commit_sha=COMMIT)
        self.assert_refused("exact blocked run")
        self.transition("blocked", message=MESSAGE)
        self.assert_refused("publication reservation exists")

    def test_refuses_legacy_publication_fence(self):
        self.transition("blocked", message=MESSAGE)
        self.auth["legacy_fences"] = dict(another=False, leases=[], publication_gaps=[GAP])
        self.write_authority()
        self.assert_refused("outstanding legacy publication fence")

    def test_refuses_queued_release(self):
        self.transition("blocked", message=MESSAGE)
        with desk._local_writer(self.work) as db:
            desk._queue_release(db, GAP, "other", None, NOW)
        self.assert_refused("without a release decision")

    def test_refuses_retired_generation(self):
        self.transition("blocked", message=MESSAGE)
        self.auth["retired"] = [LEASE]
        self.write_authority()
        self.assert_refused("live dispatched run")

    def block_publication_read(self, message):
        self.transition("push_pending", commit_sha=COMMIT)
        self.transition("pushed")
        self.transition("pr_wait")
        self.transition("blocked", message=message)

    def reconcile(self):
        return lifecycle.reconcile_blocked_push(self.work, self.run_dir, 1, DIGEST, COMMIT, now=NOW + 30)

    def test_confirmed_fork_readback_is_journaled_during_busy_fetch_and_disarm(self):
        self.block_publication_read(publisher.FORK_READBACK_UNAVAILABLE)
        before = self.row()
        self.assertEqual(lifecycle.jobs(self.work, now=NOW), [])
        job, = lifecycle.jobs(self.work, now=NOW, include_publication_read_blocks=True)
        self.assertEqual((job["phase"], job["commit_sha"]), ("blocked", COMMIT))
        ref = f"refs/heads/{GAP}-{DIGEST[:16]}"
        with ((self.work / "upstream-fetch.lock").open("ab") as lock,
              patch.object(desk.upstream, "refresh", return_value=None) as fetch,
              patch.object(publisher, "_assert_commit") as assert_commit,
              patch.object(publisher, "_ssh_git", return_value=(0, f"{COMMIT}\t{ref}\n".encode(), b"")) as ssh,
              patch.object(publisher, "create_pr") as create):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.reconcile()["phase"], "pushed")
        self.assertEqual(self.row(), dict(before, phase="pushed", message=None))
        fetch.assert_not_called()
        assert_commit.assert_called_once()
        ssh.assert_called_once_with(self.work, "ls-remote", "--exit-code", "--refs", publisher.FORK_SSH,
                                    ref, deadline=publisher.GH_TIMEOUT)
        create.assert_not_called()
        with desk._journal(self.work / "desk") as db:
            self.assertEqual(db.execute("SELECT armed FROM intake").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM release_queue").fetchone())

    def test_exact_historical_pr_read_block_requires_positive_ref_and_excludes_post(self):
        self.block_publication_read("GitHub GET: command failed (exit 124)")
        job, = lifecycle.jobs(self.work, now=NOW, include_publication_read_blocks=True)
        self.assertEqual(job["phase"], "blocked")
        before = self.row()
        with patch.object(publisher, "find_push", return_value=False) as find:
            with self.assertRaisesRegex(desk.DeskError, "exact fork ref absent"):
                self.reconcile()
        find.assert_called_once()
        self.assertEqual(self.row(), before)
        for message in ("GitHub POST: command failed (exit 124)",
                        "Operator confirmed no effect: GitHub GET: command failed (exit 124)"):
            with self.subTest(message=message):
                with desk._local_writer(self.work) as db:
                    db.execute("UPDATE lead_job SET message=?", (message,))
                self.assertEqual(lifecycle.jobs(self.work, now=NOW, include_publication_read_blocks=True), [])
                with (patch.object(publisher, "find_push") as find,
                      self.assertRaisesRegex(desk.DeskError, "exact blocked publication read")):
                    self.reconcile()
                find.assert_not_called()

    def test_historical_fetch_block_rechecks_the_exact_revision_after_readback(self):
        self.block_publication_read("upstream preflight fetch: command failed (exit 124)")
        before = self.row()

        def read_ref(*_):
            with desk._local_writer(self.work) as db:
                db.execute("UPDATE lead_job SET revision=revision+1")
            return True

        with (patch.object(publisher, "find_push", side_effect=read_ref),
              self.assertRaisesRegex(desk.DeskError, "exact blocked publication read")):
            self.reconcile()
        self.assertEqual(self.row(), dict(before, revision=2))

    def record_unsent_trace(self):
        self.transition("push_pending", commit_sha=COMMIT, message="Push outcome uncertain")
        job, = lifecycle.jobs(self.work, now=NOW)
        stage = lifecycle_runner.Runner(self.work).stage(job)
        stage.mkdir(parents=True, mode=0o700)
        trace = publisher.ForkPushTrace()
        with (patch.object(publisher, "_assert_commit"),
              patch.object(publisher, "_ssh_git", return_value=(124, b"", b"")) as read,
              self.assertRaises(publisher.ReadUnavailable)):
            publisher.push(self.work, job, COMMIT, trace=trace)
        read.assert_called_once()
        publisher.record_fork_push(self.work, stage, job, trace)
        return stage

    def recover_unsent(self):
        return lifecycle.recover_unsent_push(self.work, self.run_dir, 1, DIGEST, COMMIT, now=NOW + 30)

    def test_exact_unsent_push_resets_once_while_the_lifecycle_lock_is_held(self):
        stage = self.record_unsent_trace()
        trace = stage / "fork-push-outcome.json"
        archived = stage / "fork-push-outcome-not-sent.json"
        original, before = trace.read_bytes(), self.row()
        with (desk._desk_lock(self.work, "lifecycle.lock", "lifecycle busy"),
              patch.object(publisher, "_assert_commit"),
              patch.object(publisher, "_ssh_git", return_value=(2, b"", b"")) as ssh):
            self.assertEqual(self.recover_unsent()["phase"], "ready")
        self.assertEqual(self.row(), dict(before, phase="ready", commit_sha=None, message=None))
        self.assertEqual(archived.read_bytes(), original)
        ssh.assert_called_once_with(self.work, "ls-remote", "--exit-code", "--refs", publisher.FORK_SSH,
                                    f"refs/heads/{GAP}-{DIGEST[:16]}", deadline=publisher.GH_TIMEOUT)

        # Crash after another reservation but before installing its new trace.
        self.transition("push_pending", commit_sha=COMMIT)
        self.assertEqual(trace.read_bytes(), original)
        with (patch.object(publisher, "find_push") as read,
              self.assertRaisesRegex(desk.DeskError, "already used for this revision")):
            self.recover_unsent()
        read.assert_not_called()
        self.assertEqual(self.row()["phase"], "push_pending")

        job, = lifecycle.jobs(self.work, now=NOW)
        publisher.record_fork_push(self.work, stage, job,
                                   publisher.ForkPushTrace(stage="push", outcome="ambiguous", command="started"))
        self.assertNotEqual(trace.read_bytes(), original)
        self.assertEqual(archived.read_bytes(), original)

    def test_unsent_recovery_requires_exact_trace_before_remote_read(self):
        stage = self.record_unsent_trace()
        trace = stage / "fork-push-outcome.json"
        original = json.loads(trace.read_bytes())
        before = self.row()
        with patch.object(publisher, "find_push", return_value=False) as read:
            trace.unlink()
            with self.assertRaisesRegex(publisher.PublishError, "could not read"):
                self.recover_unsent()
            for fields in ({"command": "started"}, {"outcome": "ambiguous"}, {"revision": 2},
                           {"commit": BASE}, {"source_sha256": "0" * 64}, {"run": "different"}):
                with self.subTest(fields=fields):
                    trace.write_text(json.dumps(original | fields))
                    trace.chmod(0o600)
                    with self.assertRaisesRegex(publisher.PublishError, "never started"):
                        self.recover_unsent()
        read.assert_not_called()
        self.assertEqual(self.row(), before)

    def test_unsent_recovery_preserves_reservation_on_positive_or_raced_read(self):
        stage = self.record_unsent_trace()
        before = self.row()
        with (patch.object(publisher, "find_push", return_value=True),
              self.assertRaisesRegex(desk.DeskError, "exact fork ref is present")):
            self.recover_unsent()

        def absent_with_pending_request(*_):
            with desk._local_writer(self.work) as db:
                db.execute("INSERT INTO request(id,action,gap,lease,sent,floor) VALUES('pending','beat',?,?,?,?)",
                           (GAP, LEASE, NOW, NOW))
            return False

        with (patch.object(publisher, "find_push", side_effect=absent_with_pending_request),
              self.assertRaisesRegex(desk.DeskError, "same-generation desk request")):
            self.recover_unsent()
        self.assertEqual(self.row(), before)
        self.assertFalse((stage / "fork-push-outcome-not-sent.json").exists())

    def test_runner_resumes_only_the_proven_unsent_revision_even_while_disarmed(self):
        stage = self.record_unsent_trace()
        runner = lifecycle_runner.Runner(self.work, clock=lambda: NOW + 30)
        before = self.row()
        job, = lifecycle.jobs(self.work, now=NOW)
        exact_ref = f"refs/heads/{GAP}-{DIGEST[:16]}"
        with (patch.object(publisher, "_assert_commit"),
              patch.object(publisher, "_ssh_git", return_value=(2, b"", b"")) as ssh,
              patch.object(runner, "_notice") as notice,
              patch.object(runner, "_push") as push):
            runner.advance(job)
            self.assertEqual(self.row(), dict(before, phase="ready", commit_sha=None, message=None))
            notice.assert_called_once_with(job, "candidate-ready", recovery="unsent-fork",
                                           commit_sha=COMMIT, fork_readback="absent")
            self.assertEqual(ssh.call_count, 2)
            for args, kwargs in ssh.call_args_list:
                self.assertEqual(args, (self.work, "ls-remote", "--exit-code", "--refs",
                                        publisher.FORK_SSH, exact_ref))
                self.assertEqual(kwargs, {"deadline": publisher.GH_TIMEOUT})
            ready, = lifecycle.jobs(self.work, now=NOW)
            runner.advance(ready)
            push.assert_not_called()  # Only an armed ordinary turn may write.

            self.transition("push_pending", commit_sha=COMMIT)
            reserved, = lifecycle.jobs(self.work, now=NOW)
            runner.advance(reserved)
            self.assertEqual(self.row()["phase"], "push_pending")
            self.assertEqual(self.row()["commit_sha"], COMMIT)
            self.assertEqual(ssh.call_count, 3)  # The reused trace cannot authorize another reset.
        self.assertEqual((stage / "fork-push-outcome-not-sent.json").read_bytes(),
                         (stage / "fork-push-outcome.json").read_bytes())

    def test_runner_does_not_reset_a_started_or_missing_fork_attempt(self):
        stage = self.record_unsent_trace()
        runner = lifecycle_runner.Runner(self.work, clock=lambda: NOW + 30)
        job, = lifecycle.jobs(self.work, now=NOW)
        publisher.record_fork_push(self.work, stage, job,
                                   publisher.ForkPushTrace(stage="push", outcome="ambiguous", command="started"))
        with (patch.object(publisher, "_assert_commit"),
              patch.object(publisher, "_ssh_git", return_value=(2, b"", b"")) as ssh):
            runner.advance(job)
            self.assertEqual(self.row()["phase"], "push_pending")
            (stage / "fork-push-outcome.json").unlink()
            current, = lifecycle.jobs(self.work, now=NOW)
            runner.advance(current)
            self.assertEqual(self.row()["phase"], "push_pending")
        self.assertEqual(ssh.call_count, 2)
        self.assertFalse((stage / "fork-push-outcome-not-sent.json").exists())

    def test_runner_will_not_reset_if_the_ref_appears_after_initial_readback(self):
        stage = self.record_unsent_trace()
        runner = lifecycle_runner.Runner(self.work, clock=lambda: NOW + 30)
        job, = lifecycle.jobs(self.work, now=NOW)
        ref = f"refs/heads/{GAP}-{DIGEST[:16]}"
        present = (0, f"{COMMIT}\t{ref}\n".encode(), b"")
        with (patch.object(publisher, "_assert_commit"),
              patch.object(publisher, "_ssh_git", side_effect=[(2, b"", b""), present, present])):
            runner.advance(job)
            self.assertEqual(self.row()["phase"], "push_pending")
            current, = lifecycle.jobs(self.work, now=NOW)
            runner.advance(current)
        self.assertEqual((self.row()["phase"], self.row()["commit_sha"]), ("pushed", COMMIT))
        self.assertFalse((stage / "fork-push-outcome-not-sent.json").exists())
