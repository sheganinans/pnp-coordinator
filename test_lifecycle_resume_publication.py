"""Offline recovery of a checked publication through the private lifecycle journal."""
from argparse import Namespace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import desk
import lifecycle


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
