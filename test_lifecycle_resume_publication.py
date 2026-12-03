"""Offline recovery of a checked publication through the private lifecycle journal."""
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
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

    def fork_fixture(self):
        base, fork = self.work / "proofs", self.work / "fork"
        base.mkdir()
        fork.mkdir()
        self.git(base, "init", "-q", "--object-format=sha1")
        self.git(fork, "init", "-q", "--bare", "--object-format=sha1")
        identity = {"GIT_AUTHOR_NAME": publisher.OWNER, "GIT_AUTHOR_EMAIL": publisher.NOREPLY,
                    "GIT_COMMITTER_NAME": publisher.OWNER, "GIT_COMMITTER_EMAIL": publisher.NOREPLY,
                    "GIT_AUTHOR_DATE": f"@{int(NOW)} +0000", "GIT_COMMITTER_DATE": f"@{int(NOW)} +0000"}
        root = self.git(base, "write-tree")
        pin = self.git(base, "commit-tree", root, data=b"accepted fixture\n", env=identity)
        path = base / PATH
        path.parent.mkdir(parents=True)
        path.write_bytes(SOURCE)
        self.git(base, "add", PATH)
        tree = self.git(base, "write-tree")
        commit = self.git(base, "commit-tree", tree, "-p", pin, data=(GAP + "\n").encode(), env=identity)
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE lead_job SET base=?,ready=? WHERE lease=?",
                       (pin, json.dumps(self.ready | {"base": pin, "verifier": pin}), LEASE))
        self.transition("push_pending", commit_sha=commit)
        self.transition("pushed")
        self.transition("pr_wait")
        self.transition("blocked", message=publisher.FORK_READBACK_UNAVAILABLE)
        self.enterContext(patch.object(desk.upstream, "refresh", return_value=desk.upstream.Accepted(pin, False)))
        return base, fork, pin, commit, f"refs/heads/{GAP}-{DIGEST[:16]}"

    @staticmethod
    def git(repo, *args, data=None, env=None):
        return subprocess.check_output(["git", "-C", str(repo), *args], input=data,
                                       env=os.environ | (env or {})).decode().strip()

    def read_fork(self, fork, work, *args, deadline):
        self.assertEqual(work, self.work)
        self.assertEqual(args[:4], ("ls-remote", "--exit-code", "--refs", publisher.FORK_SSH))
        result = subprocess.run(["git", *args[:3], str(fork), args[4]], capture_output=True)
        return result.returncode, result.stdout, result.stderr

    def reconcile(self, commit):
        return lifecycle.reconcile_blocked_push(self.work, self.run_dir, 1, DIGEST, commit, now=NOW + 30)

    def test_exact_fork_ref_resumes_without_replaying_a_push(self):
        base, fork, _, commit, ref = self.fork_fixture()
        self.git(base, "push", "-q", str(fork), f"{commit}:{ref}")
        before = self.row()
        with patch.object(publisher, "_ssh_git", side_effect=lambda *a, **kw: self.read_fork(fork, *a, **kw)):
            self.assertEqual(self.reconcile(commit)["phase"], "pushed")
        self.assertEqual(self.row(), before | {"phase": "pushed", "message": None})
        self.assertEqual(self.git(fork, "rev-parse", ref), commit)

    def test_owner_loop_keeps_negative_readback_fenced_then_confirms_exact_fork(self):
        base, fork, _, commit, ref = self.fork_fixture()
        before = self.row()
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        self.assertEqual(lifecycle.jobs(self.work, now=NOW), [])
        runner = lifecycle_runner.Runner(self.work, clock=lambda: now,
                                         transport=lambda *_: self.fail("unexpected desk write"))

        class WaitedExecutor(ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                future.result(timeout=5)
                return future

        tick, now = 0, NOW + 30

        def sleep(_seconds):
            nonlocal tick, now
            tick += 1
            if tick <= 2:
                self.assertEqual(self.row(), before)
                self.assertEqual(read.call_count, 1)  # No second lookup before the cooldown.
                now += 31
                if tick == 2:
                    self.git(base, "push", "-q", str(fork), f"{commit}:{ref}")
            else:
                raise InterruptedError

        with (patch.object(lifecycle_runner, "time", SimpleNamespace(sleep=sleep)),
              patch.object(lifecycle_runner, "ThreadPoolExecutor", WaitedExecutor),
              patch.object(lifecycle, "_now", side_effect=lambda value: now if value is None else value),
              patch.object(lifecycle, "terminal_targets", return_value=()),
              patch.object(publisher, "_ssh_git", side_effect=lambda *a, **kw: self.read_fork(fork, *a, **kw)) as read,
              patch.object(publisher, "push", side_effect=AssertionError("unexpected fork replay")),
              patch.object(publisher, "create_pr", side_effect=AssertionError("unexpected PR")),
              self.assertRaises(InterruptedError)):
            runner.run()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.row(), before | {"phase": "pushed", "message": None})

    def test_missing_foreign_and_unavailable_fork_keep_the_exact_reservation(self):
        base, fork, pin, commit, ref = self.fork_fixture()
        before = self.row()
        with patch.object(publisher, "_ssh_git", side_effect=lambda *a, **kw: self.read_fork(fork, *a, **kw)):
            with self.assertRaisesRegex(desk.DeskError, "exact fork ref absent"):
                self.reconcile(commit)
            self.assertEqual(self.row(), before)
            self.git(base, "push", "-q", str(fork), f"{pin}:{ref}")
            with self.assertRaisesRegex(publisher.PublishError, "fork ref differs"):
                self.reconcile(commit)
            self.assertEqual(self.row(), before)
        with patch.object(publisher, "_ssh_git", return_value=(128, b"", b"transport failed")):
            with self.assertRaisesRegex(publisher.PublishError, "could not reconcile the exact fork ref"):
                self.reconcile(commit)
        self.assertEqual(self.row(), before)

    def test_fresh_stop_and_generation_change_after_exact_readback_refuse(self):
        base, fork, pin, commit, ref = self.fork_fixture()
        self.git(base, "push", "-q", str(fork), f"{commit}:{ref}")
        before = self.row()
        with (patch.object(publisher, "_ssh_git", side_effect=lambda *a, **kw: self.read_fork(fork, *a, **kw)),
              patch.object(desk.upstream, "refresh", return_value=None)):
            with self.assertRaisesRegex(desk.DeskError, "could not refresh upstream STOP"):
                self.reconcile(commit)
        self.assertEqual(self.row(), before)

        def changing_read(*args, **kwargs):
            result = self.read_fork(fork, *args, **kwargs)
            # This writer must not be held back by a read transaction spanning the remote call.
            with desk._local_writer(self.work) as db:
                db.execute("UPDATE lead_job SET revision=2 WHERE lease=?", (LEASE,))
            return result

        with patch.object(publisher, "_ssh_git", side_effect=changing_read):
            with self.assertRaisesRegex(desk.DeskError, "expected the exact blocked fork readback"):
                self.reconcile(commit)
        self.assertEqual(self.row(), before | {"revision": 2})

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
