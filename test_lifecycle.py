"""Offline tests using real lease journals, scratch files and injected desk replies."""
from argparse import Namespace
from base64 import urlsafe_b64decode
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha1, sha256
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import brief
import desk
import lifecycle
from lifecycle_runner import Runner, publisher


BASE = "a" * 40
GAP = "L-meta-42"
NOW = 1_700_000_000.0
SOURCE = "-- fixture π\r\ntheorem fixture : True := trivial\n".encode()


class Lifecycle(unittest.TestCase):
    def setUp(self):
        scratch = desk.WORK / "verify"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=scratch, prefix="lifecycle-test.")
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.auth = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff="offline lifecycle fixture")
        authority = self.work / "authority.json"
        authority.write_text(json.dumps(self.auth))
        authority.chmod(0o600)
        self.now = NOW
        step = patch.object(desk.upstream, "terminal_step", return_value=False)
        self.step_status = step.start()
        self.addCleanup(step.stop)

    def grant(self, n=1, gap=GAP, level="solid", kind="check", search=False):
        lease = str(UUID(int=n))
        stem = gap.replace("-", "_")
        expiry = datetime.fromtimestamp(self.now + 3600, timezone.utc).isoformat()
        receipt = {"gap": {"id": gap, "file": f"lean/PEqualNP/Outside/{stem}.lean", "kind": kind,
                           "module": f"PEqualNP.Outside.{stem}", "statement": "True", "imports": [],
                           "level": level}, "lease": {"id": lease, "expires_at": expiry}}
        if kind == "value":
            receipt["gap"] = {
                "id": gap, "kind": kind, "level": level, "imports": [],
                "file_form": f"lean/PEqualNP/Outside/V_{stem[2:]}__k<k>.lean",
                "template": "(@@VALUE@@ : Nat) = (@@VALUE@@ : Nat)", "value_holes": 2, "value_max": 8,
            }
        if search:
            receipt["gap"]["shard_spec"] = "bounded enumeration"
            receipt.update(shard=0, shards=2)
        body = json.dumps(receipt).encode()
        with desk.writer(self.work) as db, db:
            result = desk.apply_reply(db, {"action": "next"}, desk.Reply(200, None, body), self.now,
                                      self.auth, self.now)
        self.assertEqual(result, (f"grant {gap}", 0))
        return lease, body

    def run_dir(self, name="prepared"):
        run = self.work / "runs" / name
        (run / "scratch").mkdir(parents=True)
        return run

    def issue(self, *, level="solid", kind="check", search=False, dispatch=True):
        lease, body = self.grant(level=level, kind=kind, search=search)
        run = self.run_dir()
        cap = lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now)
        if dispatch:
            self.ack(run)
        return lease, body, run, cap

    def ack(self, run, gap=GAP):
        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, gap, self.now, run=str(run))

    def dispatch(self, command, transport, *, gap=GAP, **kwargs):
        with desk.writer(self.work) as db:
            return desk.dispatch(db, Namespace(command=command, gap=gap, **kwargs), self.auth,
                                 lambda: self.now, transport)

    def inspect(self, cap):
        return lifecycle.inspect(self.work, cap, now=self.now)

    def finish(self, cap, reason="missing_lemma", evidence="first unresolved premise"):
        return lifecycle.finish(self.work, cap, reason, evidence, now=self.now)

    def submit(self, cap, name="proof.lean", data=SOURCE):
        return lifecycle.submit(self.work, cap, name, sha256(data).hexdigest(), now=self.now)

    def write_candidate(self, run, data=SOURCE, name="proof.lean"):
        path = run / "scratch" / name
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def jobs(self):
        return lifecycle.jobs(self.work, now=self.now)

    def job(self):
        jobs = self.jobs()
        self.assertEqual(len(jobs), 1)
        return jobs[0]

    def transition(self, job, phase, **fields):
        return lifecycle.transition(self.work, job, phase, now=self.now, **fields)

    def query(self, statement, *args):
        with desk._journal(self.work / "desk") as db:
            return db.execute(statement, args).fetchall()

    def ready_runner(self):
        lease, _, run, cap = self.issue()
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        calls.verify.return_value = {"git_blob": "f" * 40}
        calls.make_commit.return_value = "b" * 40
        calls.find_push.return_value = True
        calls.find_pr.return_value = None
        calls.create_pr.return_value = 12345
        calls.beat = Mock()
        expiry = datetime.fromtimestamp(self.now + 1200, timezone.utc).isoformat()
        calls.beat.return_value = desk.Reply(
            200, None, json.dumps({"lease": {"id": lease, "expires_at": expiry}}).encode())
        runner = Runner(self.work, clock=lambda: self.now, transport=calls.beat, publish=calls)
        runner.verify(self.job())
        runner.advance(self.job())
        runner.advance(self.job())
        self.assertEqual(self.inspect(cap)["phase"], "pr_wait")
        return runner, calls, lease, cap

    def reoffered_candidate(self, *, gap=GAP, data=SOURCE):
        def ready(job):
            _, path, blob = publisher._candidate(job)
            return {"base": job["base"], "gap": job["gap"], "path": path, "git_blob": blob,
                    "mode": "check", "verifier": BASE, "statement_sha256": sha256(b"True").hexdigest(),
                    "ready_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat()}

        _, receipt, old_run, old_cap = self.issue()
        self.write_candidate(old_run)
        self.submit(old_cap)
        old_head = "b8869b6a037a441f847c9d29713503e8eaca557c"
        self.assertTrue(self.transition(self.job(), "pr_pending", ready=ready(self.job()),
                                        commit_sha=old_head, pr=114281))
        old = self.job()
        self.assertTrue(lifecycle.submitted(self.work, old, old["pr"], now=self.now))
        released = desk.Reply(200, None, json.dumps({"released": GAP, "reason": "submitted"}).encode())
        self.assertEqual(self.dispatch("release", lambda *_: released, reason="submitted", program=None),
                         (0, "released"))

        self.now += 30
        lease = str(UUID(int=2))
        payload = json.loads(receipt)
        stem = gap.replace("-", "_")
        payload["gap"].update(id=gap, file=f"lean/PEqualNP/Outside/{stem}.lean", module=f"PEqualNP.Outside.{stem}")
        payload["lease"]["id"] = lease
        offered = desk.Reply(200, None, json.dumps(payload).encode())
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        self.assertEqual(self.dispatch("next", lambda *_: offered, hard=False), (0, f"grant {gap}"))
        self.assertEqual(self.query("SELECT mode FROM request_intake")[0][0], "ordinary")
        run = self.run_dir("reoffer")
        cap = lifecycle.issue(self.work, gap, lease, run, "d" * 40, now=self.now)
        self.ack(run, gap)
        self.write_candidate(run, data=data)
        self.submit(cap, data=data)
        self.assertTrue(self.transition(self.job(), "ready", ready=ready(self.job())))
        return old, self.job(), cap

    @staticmethod
    def old_pr_readback(old):
        branch = publisher._branch(old)
        pr = {"number": old["pr"], "user": {"login": publisher.OWNER},
              "html_url": f"https://github.com/{publisher.REPO}/pull/{old['pr']}",
              "head": {"ref": branch, "repo": {"full_name": publisher.FORK}, "sha": old["commit_sha"]},
              "base": {"ref": "main", "repo": {"full_name": publisher.REPO}, "sha": BASE},
              "body": f"Lease: {old['lease']}\n", "changed_files": 1, "state": "open", "merged": False}
        files = [{"filename": old["ready"]["path"], "status": "added", "sha": old["ready"]["git_blob"]}]
        return branch, pr, files

    @contextmanager
    def readback_only(self, replies, fork):
        with (patch.object(publisher, "preflight"), patch.object(publisher, "_assert_commit") as assert_commit,
              patch.object(publisher, "_gh", side_effect=replies) as gh,
              patch.object(publisher, "_ssh_git", return_value=fork) as ssh,
              patch.object(publisher, "make_commit") as make_commit,
              patch.object(publisher, "push") as push, patch.object(publisher, "create_pr") as create):
            yield assert_commit, gh, ssh
        make_commit.assert_not_called()
        push.assert_not_called()
        create.assert_not_called()

    def test_reoffered_exact_own_pr_releases_without_reservation(self):
        old, new, cap = self.reoffered_candidate()
        branch, pr, files = self.old_pr_readback(old)
        output = f"{old['commit_sha']}\trefs/heads/{branch}\n".encode()
        with self.readback_only([pr, files], (0, output, b"")) as (assert_commit, gh, ssh):
            Runner(self.work, clock=lambda: self.now, transport=self.fail).advance(new)
        self.assertEqual([c.args[:2] for c in gh.call_args_list],
                         [("GET", "pulls/114281"), ("GET", "pulls/114281/files")])
        self.assertEqual([c.args[1]["lease"] for c in assert_commit.call_args_list], [old["lease"]] * 2)
        ssh.assert_called_once_with(self.work, "ls-remote", "--exit-code", "--refs", publisher.FORK_SSH,
                                    f"refs/heads/{branch}", deadline=publisher.GH_TIMEOUT)
        status = self.inspect(cap)
        self.assertEqual((status["phase"], status["reason"], status["release"], status["pr"]),
                         ("release", "other", "queued", None))
        self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (new["lease"], "other"))
        self.assertEqual(self.query("SELECT commit_sha,pr FROM lead_job WHERE lease=?", new["lease"])[0][:],
                         (None, None))
        self.assertEqual(self.query("SELECT phase,commit_sha,pr FROM lead_job WHERE lease=?", old["lease"])[0][:],
                         ("submitted", old["commit_sha"], old["pr"]))

    def test_reoffered_pr_readback_checks_owner_path_blob_and_old_lease(self):
        old, new, _ = self.reoffered_candidate()
        _, pr, files = self.old_pr_readback(old)
        bad_owner = {**pr, "user": {"login": "unrelated"}}
        bad_path = {**files[0], "filename": "different.lean"}
        bad_blob = {**files[0], "sha": "f" * 40}
        for job, replies, message in (
            (old, [bad_owner], "identity differs"),
            (old, [pr, [bad_path]], "does not add exactly the checked blob"),
            (old, [pr, [bad_blob]], "does not add exactly the checked blob"),
            (new, [pr], "does not identify this exact lease"),
        ):
            with (self.subTest(message=message), patch.object(publisher, "_assert_commit"),
                  patch.object(publisher, "_gh", side_effect=replies),
                  self.assertRaisesRegex(publisher.PublishError, message)):
                publisher.confirm_pr(self.work, job, job["ready"], old["commit_sha"], old["pr"])

    def assert_reoffer_publishes_normally(self, **candidate):
        _, new, cap = self.reoffered_candidate(**candidate)
        calls = Mock(spec=publisher)
        new_head = "0712afbf" + "1" * 32
        calls.make_commit.return_value = new_head
        Runner(self.work, clock=lambda: self.now, publish=calls).advance(new)
        calls.confirm_pr.assert_not_called()
        calls.find_pr.assert_not_called()
        calls.find_push.assert_not_called()
        self.assertEqual(calls.push.call_args.args[2], new_head)
        self.assertEqual(self.inspect(cap)["phase"], "pushed")
        self.assertEqual(self.query("SELECT reason FROM release_queue"), [])

    def test_reoffered_changed_blob_publishes_normally(self):
        self.assert_reoffer_publishes_normally(data=SOURCE + b"-- different\n")

    def test_unrelated_ordinary_intake_publishes_normally(self):
        self.assert_reoffer_publishes_normally(gap="L-meta-43")

    def assert_reoffer_blocked(self, new, cap, message):
        status = self.inspect(cap)
        self.assertEqual(status["phase"], "blocked")
        self.assertIn(message, status["message"])
        self.assertEqual(self.query("SELECT reason FROM release_queue"), [])
        self.assertEqual(self.query("SELECT commit_sha,pr FROM lead_job WHERE lease=?", new["lease"])[0][:],
                         (None, None))

    def test_reoffered_ambiguous_old_pr_stops_before_any_reservation(self):
        old, new, cap = self.reoffered_candidate()
        _, pr, files = self.old_pr_readback(old)
        with self.readback_only([pr, files * 2], None) as (_, _, ssh):
            Runner(self.work, clock=lambda: self.now, transport=self.fail).advance(new)
        ssh.assert_not_called()
        self.assert_reoffer_blocked(new, cap, "does not add exactly the checked blob")

    def test_reoffered_old_pr_head_changes_before_fork_readback(self):
        old, new, cap = self.reoffered_candidate()
        branch, pr, files = self.old_pr_readback(old)
        new_head = "0712afbf" + "1" * 32
        output = f"{new_head}\trefs/heads/{branch}\n".encode()
        with self.readback_only([pr, files], (0, output, b"")) as (_, _, ssh):
            Runner(self.work, clock=lambda: self.now, transport=self.fail).advance(new)
        ssh.assert_called_once()
        self.assert_reoffer_blocked(new, cap, "fork ref differs")

    def test_reoffered_collision_does_not_clear_a_concurrent_uncertain_reservation(self):
        old, new, cap = self.reoffered_candidate()
        calls = Mock(spec=publisher)
        new_head = "0712afbf" + "1" * 32

        def fork_readback(_work, job, head):
            if job["lease"] == old["lease"]:
                self.assertEqual(head, old["commit_sha"])
                self.assertTrue(self.transition(new, "push_pending", commit_sha=new_head))
                return True
            self.assertEqual((job["lease"], head), (new["lease"], new_head))
            raise publisher.PublishError("fork ref differs from the checked commit")

        calls.find_push.side_effect = fork_readback
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        runner.advance(new)
        runner.advance(self.job())
        calls.confirm_pr.assert_called_once()
        calls.make_commit.assert_not_called()
        calls.push.assert_not_called()
        calls.find_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "push_pending")
        self.assertEqual(self.query("SELECT commit_sha,pr FROM lead_job WHERE lease=?", new["lease"])[0][:],
                         (new_head, None))
        self.assertEqual(self.query("SELECT reason FROM release_queue"), [])

    @unittest.skipUnless(find_spec("checked_pool"), "checked pool is supplied by the live overlay")
    def test_checked_pool_rejects_any_local_publication_even_for_changed_bytes(self):
        import checked_pool

        old, new, _ = self.reoffered_candidate(data=SOURCE + b"-- different\n")
        self.assertNotEqual(old["ready"]["git_blob"], new["ready"]["git_blob"])
        with desk._local_writer(self.work) as db:
            for field in ("pr", "commit_sha"):
                with self.subTest(field=field):
                    db.execute("UPDATE lead_job SET pr=?,commit_sha=? WHERE lease=?",
                               (old["pr"] if field == "pr" else None,
                                old["commit_sha"] if field == "commit_sha" else None, old["lease"]))
                    with self.assertRaisesRegex(checked_pool._Rejected, "publication-recorded"):
                        checked_pool._local_guard(db, {"gap": GAP, "source_sha256": new["source_sha"]}, {})

    def test_prove_receipt_checks_the_recorded_statement_through_publication(self):
        _, raw, run, cap = self.issue(kind="prove")
        posted, _ = brief._receipt_fields(json.loads(raw))
        self.assertEqual((posted["kind"], posted["statement"]), ("check", "True"))
        self.write_candidate(run)
        self.assertEqual(self.submit(cap)["phase"], "queued")
        job = self.job()
        ready = {
            "ready_at": "2026-11-26T01:02:03+00:00", "base": BASE, "verifier": BASE,
            "gap": GAP, "mode": "check", "path": posted["file"],
            "git_blob": sha1(b"blob %d\0" % len(SOURCE) + SOURCE).hexdigest(),
            "statement_sha256": sha256(b"True").hexdigest(),
        }
        publisher._ready(job, ready)
        with self.assertRaises(publisher.PublishError):
            publisher._ready(job, {**ready, "mode": "refute"})

    def test_refute_tag_binds_the_unchanged_statement_to_authoritative_check(self):
        lease, raw = self.grant(kind="refute")
        run = self.run_dir()
        binding = desk.upstream.RefuteBinding("check", sha256(raw).hexdigest(), "c" * 64, self.now)
        stale = desk.upstream.RefuteBinding("check", sha256(b"another generation").hexdigest(), "c" * 64, self.now)
        with self.assertRaisesRegex(desk.DeskError, "requires its exact authoritative"):
            lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now)
        with patch.object(desk.upstream, "_git", return_value=b"b" * 40 + b"\n"):
            with self.assertRaisesRegex(desk.DeskError, "not for this exact lease"):
                lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now, refute_binding=stale)
            cap = lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now, refute_binding=binding)
        self.ack(run)
        self.write_candidate(run)
        self.assertEqual(self.submit(cap)["phase"], "queued")
        job = self.job()
        self.assertEqual(job["receipt"], raw)
        self.assertEqual((publisher._gap(job)["kind"], publisher._gap(job)["statement"]), ("check", "True"))
        ready = {
            "ready_at": "2026-11-26T01:02:03+00:00", "base": BASE, "verifier": BASE,
            "gap": GAP, "mode": "check", "path": "lean/PEqualNP/Outside/L_meta_42.lean",
            "git_blob": sha1(b"blob %d\0" % len(SOURCE) + SOURCE).hexdigest(),
            "statement_sha256": sha256(b"True").hexdigest(),
        }
        publisher._ready(job, ready)
        with self.assertRaises(publisher.PublishError):
            publisher._ready(job, {**ready, "mode": "refute"})

    def test_value_candidate_freezes_name_with_bytes_and_binds_readiness(self):
        _, _, run, cap = self.issue(kind="value")
        name = "V_meta_42__k3.lean"
        source = b"theorem PEqualNP.Outside.V_meta_42__k3 : (3 : Nat) = (3 : Nat) := rfl\n"
        for wrong in ("V_meta_42__k03.lean", "V_meta_42__k9.lean", "V_meta_43__k3.lean"):
            self.write_candidate(run, source, wrong)
            with self.assertRaises(ValueError):
                self.submit(cap, wrong, source)
        path = self.write_candidate(run, source, name)
        self.assertEqual(self.submit(cap, name, source)["revision"], 1)
        path.unlink()
        self.assertEqual(self.submit(cap, name, source)["revision"], 1)
        with self.assertRaisesRegex(desk.DeskError, "not accepting a new candidate"):
            self.submit(cap, "V_meta_42__k4.lean", source)
        job = self.job()
        statement = "(3 : Nat) = (3 : Nat)"
        git_blob = sha1(b"blob %d\0" % len(source) + source).hexdigest()
        ready = {
            "ready_at": "2026-11-26T01:02:03+00:00", "base": BASE, "verifier": BASE,
            "gap": GAP, "mode": "check", "path": f"lean/PEqualNP/Outside/{name}",
            "git_blob": git_blob, "statement_sha256": sha256(statement.encode()).hexdigest(),
        }
        self.assertEqual(job["source"], source)
        self.assertEqual(publisher._gap(job)["statement"], statement)
        publisher._ready(job, ready)
        with self.assertRaises(publisher.PublishError):
            publisher._ready(job, {**ready, "path": ready["path"].replace("__k3", "__k4")})

    def test_two_queued_checks_overlap_and_leave_publication_free(self):
        caps = {}
        fenced = "L-meta-40"
        for n, gap in enumerate((fenced, GAP, "L-meta-43", "L-meta-44"), 1):
            lease, _ = self.grant(n, gap)
            run = self.run_dir(gap)
            caps[gap] = lifecycle.issue(self.work, gap, lease, run, BASE, now=self.now)
            self.ack(run, gap)
            self.write_candidate(run)
            self.submit(caps[gap])
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        prior = "L-meta-44"
        ready = {"git_blob": "f" * 40}
        self.assertTrue(self.transition(next(j for j in self.jobs() if j["gap"] == prior), "checking"))
        self.assertTrue(self.transition(next(j for j in self.jobs() if j["gap"] == prior), "ready", ready=ready))
        for phase in ("checking", "ready", "push_pending", "pushed", "pr_wait"):
            self.assertTrue(self.transition(next(j for j in self.jobs() if j["gap"] == fenced), phase))
        with self.assertRaises(desk.DeskError):
            self.dispatch("beat", lambda *_: desk.Reply(500, None, b"error code: 1101\n"), gap=fenced)

        both = Barrier(2, timeout=5)
        published = Event()
        calls = Mock(spec=publisher)

        def verify(*_):
            both.wait()
            if not published.wait(5):
                raise TimeoutError("publication was blocked by checks")
            return ready

        calls.verify.side_effect = verify
        calls.make_commit.return_value = "b" * 40
        calls.push.side_effect = lambda *_: published.set()
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        with patch("lifecycle_runner.time.sleep", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                runner.run(2)
        self.assertEqual({gap: self.inspect(cap)["phase"] for gap, cap in caps.items()},
                         {fenced: "pr_wait", GAP: "ready", "L-meta-43": "ready", prior: "pushed"})
        self.assertEqual(calls.verify.call_count, 2)

    def test_runner_requires_exact_beat_then_creates_and_queues_submitted(self):
        notices = StringIO()
        with redirect_stdout(notices):
            runner, calls, lease, cap = self.ready_runner()
        signals = [line.split(' ', 3) for line in notices.getvalue().splitlines()
                   if line.startswith(('lifecycle candidate-ready ', 'lifecycle converting '))]
        self.assertEqual([(kind, gap) for _, kind, gap, _ in signals],
                         [('candidate-ready', GAP), ('converting', GAP)])
        self.assertEqual([json.loads(data) for _, _, _, data in signals],
                         [{'run': Path(self.job()['run']).name, 'revision': 1}] * 2)
        with desk._desk_lock(self.work, "lifecycle.lock", "runner active"):
            plan = desk._schedule_plan(desk.status(self.work, self.now), self.now)
            self.assertIsNone(plan.blocker)
            self.assertEqual(plan.action.command, "next")
        with self.assertRaisesRegex(desk.DeskError, "publication in progress"):
            self.dispatch("release", lambda *_: self.fail("release during publication"),
                          reason="other", program=None)
        with self.assertRaisesRegex(desk.DeskError, "publication in progress"):
            with desk._local_writer(self.work) as db:
                desk._queue_release(db, GAP, "missing_lemma", None, self.now)
        sent = self.now
        empty = desk.Reply(200, "900", b'{"gap":null,"retry_after_s":600}')
        self.assertEqual(self.dispatch("next", lambda *_: empty, hard=False), (1, "empty (60-second poll)"))
        state = desk.status(self.work, self.now)
        self.assertEqual((state["turn_at"], state["not_before"]), (sent + 5, sent + 60))
        self.assertEqual(desk.main(["drain"], work=self.work, clock=lambda: self.now), 0)
        self.assertTrue(desk.status(self.work, self.now)["intake_armed"])
        self.assertEqual(desk._schedule_plan(desk.status(self.work, self.now), self.now).blocker, "draining")
        self.now = sent + 4
        runner.advance(self.job())
        calls.beat.assert_not_called()
        self.now = sent + 5
        # A still-unresolved release for the superseded generation of this
        # same gap must not fence this generation's final beat and PR.
        old = str(UUID(int=2))
        with desk._local_writer(self.work) as db:
            previous = json.loads(db.execute("SELECT receipt FROM lease WHERE id=?", (lease,)).fetchone()[0])
            previous["lease"]["id"] = old
            db.execute("INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES (?,?,?,?,'superseded')",
                       (old, GAP, json.dumps(previous), self.now - 60))
            db.execute("""INSERT INTO request(id,action,gap,lease,reason,sent,floor)
                          VALUES (?,'release',?,?,'other',?,?)""",
                       ("2" * 24, GAP, old, self.now - 60, self.now - 60))
        runner.advance(self.job())
        self.assertEqual([call[0] for call in calls.mock_calls], [
            "verify", "preflight", "make_commit", "push", "preflight", "find_pr",
            "find_push", "confirm_actor", "beat", "create_pr", "confirm_pr",
        ])
        calls.beat.assert_called_once_with("beat", {"lease": lease})
        status = self.inspect(cap)
        self.assertEqual((status["phase"], status["pr"], status["release"]), ("submitted", 12345, "queued"))
        self.now += 30
        timings = lifecycle.inventory(self.work, now=self.now)[0]["timings_s"]
        self.assertEqual(timings, {"queue": 0, "checker": 0, "pass_to_pr": 5})

    def test_runner_restarts_after_uncertain_pr_without_reposting(self):
        runner, calls, _, cap = self.ready_runner()
        calls.create_pr.side_effect = OSError("reply lost")
        runner.advance(self.job())
        self.assertEqual(self.inspect(cap)["phase"], "pr_pending")
        restarted = Runner(self.work, clock=lambda: self.now, transport=calls.beat, publish=calls)
        restarted.advance(self.job())
        self.assertIsNone(self.inspect(cap)["release"])
        calls.find_pr.return_value = 12345
        restarted.advance(self.job())
        calls.create_pr.assert_called_once()
        calls.beat.assert_called_once()
        self.assertEqual(self.inspect(cap)["release"], "queued")

    def test_runner_never_creates_after_the_exact_grant_is_lost(self):
        runner, calls, _, cap = self.ready_runner()
        calls.beat.return_value = desk.Reply(410, None, b"{}")
        runner.advance(self.job())
        self.assertTrue(self.inspect(cap)["stale"])
        self.assertEqual(self.jobs(), [])
        calls.create_pr.assert_not_called()
        calls.confirm_pr.assert_not_called()

    def test_runner_operator_reconciliation_requires_exact_absence_and_never_replays(self):
        runner, calls, _, cap = self.ready_runner()
        calls.create_pr.side_effect = OSError("reply lost")
        runner.advance(self.job())
        run = Path(self.job()["run"])
        with self.assertRaises(desk.DeskError):
            runner.resolve_no_effect(run.with_name("different-run"), "independent evidence")
        calls.find_pr.return_value = 12345
        with self.assertRaises(desk.DeskError):
            runner.resolve_no_effect(run, "independent evidence")
        calls.find_pr.return_value = None
        runner.resolve_no_effect(run, "independent evidence")
        self.assertEqual(self.inspect(cap)["phase"], "blocked")
        self.assertIsNone(self.inspect(cap)["release"])
        calls.create_pr.assert_called_once()
        with self.assertRaisesRegex(desk.DeskError, "publication state exists"):
            lifecycle.retry_check(self.work, run, 1, now=self.now)
        self.assertEqual(self.inspect(cap)["revision"], 1)

    def test_checker_deadline_keeps_frozen_bytes_and_queues_exact_release(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)

        def expire(*_):
            self.now += publisher.CHECK_TIMEOUT
            raise publisher.CheckTimedOut("local checker budget exhausted, no verdict")

        calls.verify.side_effect = expire
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        runner.verify(self.job())
        status = self.inspect(cap)
        self.assertEqual((status["phase"], status["reason"], status["release"], status["pr"]),
                         ("release", "out_of_time", "queued", None))
        self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (lease, "out_of_time"))
        self.assertEqual(self.query("SELECT source FROM lead_job WHERE lease=?", lease)[0][0], SOURCE)
        self.assertEqual(lifecycle.inventory(self.work, now=self.now)[0]["timings_s"]["checker"],
                         publisher.CHECK_TIMEOUT)
        self.assertEqual(self.jobs(), [])
        calls.make_commit.assert_not_called()
        calls.push.assert_not_called()
        calls.create_pr.assert_not_called()

    def test_late_checker_deadline_cannot_release_a_replacement_revision(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        replacement = SOURCE + b'-- different candidate\n'

        def replace_before_deadline(*_):
            self.assertTrue(self.transition(self.job(), "repair"))
            self.write_candidate(run, data=replacement)
            self.submit(cap, data=replacement)
            raise publisher.CheckTimedOut("old verifier exceeded its budget")

        calls.verify.side_effect = replace_before_deadline
        Runner(self.work, clock=lambda: self.now, publish=calls).verify(self.job())
        job = self.job()
        self.assertEqual((job["revision"], job["phase"], job["source"]), (2, "queued", replacement))
        self.assertEqual(self.query("SELECT reason FROM release_queue"), [])

    def test_checker_retry_replays_frozen_bytes_and_measures_new_attempt(self):
        _, _, run, cap = self.issue()
        candidate = self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        calls.verify.side_effect = publisher.PublishError("verifier is incompatible")
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        runner.verify(self.job())
        self.assertEqual(self.inspect(cap)["phase"], "blocked")
        candidate.unlink()  # Recovery needs only the exact frozen snapshot, not scratch.
        with self.assertRaisesRegex(desk.DeskError, "exact blocked revision"):
            lifecycle.retry_check(self.work, run, 2, now=self.now)

        self.now += 30
        queued = lifecycle.retry_check(self.work, run, 1, now=self.now)
        self.assertEqual((queued["phase"], queued["revision"]), ("queued", 2))
        with self.assertRaisesRegex(desk.DeskError, "exact blocked revision"):
            lifecycle.retry_check(self.work, run, 1, now=self.now)
        self.now += 4

        def timings():
            return lifecycle.inventory(self.work, now=self.now)[0]["timings_s"]

        self.assertEqual(timings(), {"queue": 4, "checker": None, "pass_to_pr": None})

        def verify(work, job, stage):
            self.assertEqual((job["source"], job["base"], stage.name), (SOURCE, BASE, "2"))
            self.now += 7
            self.assertEqual(timings(), {"queue": 4, "checker": 7, "pass_to_pr": None})
            return {"git_blob": "f" * 40}

        calls.verify.side_effect = verify
        runner.verify(self.job())
        calls.push.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "ready")
        self.now += 13
        self.assertEqual(timings(), {"queue": 4, "checker": 7, "pass_to_pr": 13})

    def test_forward_recheck_replaces_readiness_not_bytes_and_refuses_a_fork_reservation(self):
        pin = "b" * 40
        accepted = desk.upstream.Accepted(pin, False)
        for reserved in (False, True):
            with (self.subTest(reserved=reserved), tempfile.TemporaryDirectory(dir=self.work) as work,
                  patch.object(self, "work", Path(work))):
                authority = self.work / "authority.json"
                authority.write_text(json.dumps(self.auth))
                authority.chmod(0o600)
                _, _, run, cap = self.issue()
                candidate = self.write_candidate(run)
                self.submit(cap)
                self.assertTrue(self.transition(self.job(), "checking"))
                self.assertTrue(self.transition(self.job(), "ready", ready={"base": BASE}))
                if reserved:
                    self.assertTrue(self.transition(self.job(), "push_pending", commit_sha="c" * 40))
                self.assertTrue(self.transition(self.job(), "blocked"))
                candidate.unlink()
                with (patch.object(desk.upstream, "accepted", return_value=accepted),
                      patch.object(desk.upstream, "_git", return_value=b"")):
                    with self.assertRaisesRegex(desk.DeskError, "exact current accepted pin"):
                        lifecycle.retry_check(self.work, run, 1, now=self.now, pin="d" * 40)
                    if reserved:
                        with self.assertRaisesRegex(desk.DeskError, "publication state exists"):
                            lifecycle.retry_check(self.work, run, 1, now=self.now, pin=pin)
                        self.assertEqual(self.inspect(cap)["revision"], 1)
                    else:
                        lifecycle.retry_check(self.work, run, 1, now=self.now, pin=pin)
                        job = self.job()
                        self.assertEqual((job["phase"], job["revision"], job["base"], job["ready"], job["source"]),
                                         ("queued", 2, pin, None, SOURCE))

    def test_accepted_path_skips_checker_or_push_and_queues_exact_release(self):
        for stage in ("verify", "preflight"):
            with (self.subTest(stage=stage), tempfile.TemporaryDirectory(dir=self.work) as work,
                  patch.object(self, "work", Path(work))):
                authority = self.work / "authority.json"
                authority.write_text(json.dumps(self.auth))
                authority.chmod(0o600)
                lease, _, run, cap = self.issue()
                self.write_candidate(run)
                self.submit(cap)
                with desk._local_writer(self.work) as db:
                    db.execute("UPDATE intake SET armed=1")
                calls = Mock(spec=publisher)
                calls.verify.return_value = {"git_blob": "f" * 40}
                getattr(calls, stage).side_effect = publisher.Settled("accepted exact path at " + BASE)
                runner = Runner(self.work, clock=lambda: self.now, publish=calls)
                runner.verify(self.job())
                if stage == "preflight":
                    runner.advance(self.job())
                calls.make_commit.assert_not_called()
                calls.push.assert_not_called()
                calls.create_pr.assert_not_called()
                status = self.inspect(cap)
                self.assertEqual((status["phase"], status["reason"], status["release"]), ("release", "other", "queued"))
                self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (lease, "other"))
                self.assertIn(BASE, status["message"])

    def test_exact_terminal_step_settles_before_build_or_fork_write(self):
        for stage in ("check", "push"):
            with (self.subTest(stage=stage), tempfile.TemporaryDirectory(dir=self.work) as work,
                  patch.object(self, "work", Path(work))):
                authority = self.work / "authority.json"
                authority.write_text(json.dumps(self.auth))
                authority.chmod(0o600)
                lease, _, run, cap = self.issue()
                self.write_candidate(run)
                self.submit(cap)
                with desk._local_writer(self.work) as db:
                    db.execute("UPDATE intake SET armed=1")
                calls = Mock(spec=publisher)
                calls.verify.return_value = {"git_blob": "f" * 40}
                runner = Runner(self.work, clock=lambda: self.now, publish=calls,
                                transport=lambda *_: self.fail("status probe took a transport turn"))
                self.step_status.reset_mock()
                self.step_status.return_value = stage == "check"
                runner.verify(self.job())
                if stage == "push":
                    self.step_status.return_value = True
                    runner.advance(self.job())
                    calls.verify.assert_called_once()
                    calls.preflight.assert_called_once()
                else:
                    calls.verify.assert_not_called()
                self.assertEqual([call.args for call in self.step_status.call_args_list],
                                 [(GAP,)] * (1 if stage == "check" else 2))
                calls.make_commit.assert_not_called()
                calls.push.assert_not_called()
                calls.create_pr.assert_not_called()
                self.assertEqual(self.query("SELECT id FROM request"), [])
                self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (lease, "other"))
                self.assertIn("not_open", self.inspect(cap)["message"])

    def test_terminal_step_after_fork_write_preserves_exact_reservation(self):
        runner, calls, lease, cap = self.ready_runner()
        job = self.job()
        with self.assertRaises(desk.DeskError):
            runner.resolve_no_effect(Path(job["run"]), "no write")
        self.step_status.return_value = True
        runner.advance(job)
        parked = self.job()
        self.assertEqual((parked["phase"], parked["revision"], parked["commit_sha"]),
                         ("pr_wait", job["revision"], job["commit_sha"]))
        self.assertIn("not_open", parked["message"])
        self.assertEqual(self.query("SELECT sent FROM request"), [])
        self.assertEqual(self.query("SELECT lease FROM release_queue"), [])
        with self.assertRaisesRegex(desk.DeskError, "publication in progress"):
            with desk._local_writer(self.work) as db:
                desk._queue_release(db, GAP, "other", None, self.now)
        calls.reset_mock()
        self.step_status.reset_mock()
        runner.advance(parked)
        self.assertEqual(calls.mock_calls, [])
        self.step_status.assert_not_called()
        calls.find_pr.return_value = 12345
        with self.assertRaises(desk.DeskError):
            runner.resolve_no_effect(Path(job["run"]), "operator evidence of no POST")
        calls.find_pr.return_value = None
        runner.resolve_no_effect(Path(job["run"]), "operator evidence of no POST")
        calls.beat.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.query("SELECT phase,commit_sha FROM lead_job WHERE lease=?", lease)[0][:],
                         ("blocked", job["commit_sha"]))
        self.assertIsNone(self.inspect(cap)["release"])

    def test_stop_prevents_build_and_new_push_without_consuming_candidate(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        calls = Mock(spec=publisher)
        calls.verify.return_value = {"git_blob": "f" * 40}
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        stop = desk.upstream.Accepted("e" * 40, True)
        clear = desk.upstream.Accepted(BASE, False)
        with patch.object(desk.upstream, "accepted", return_value=stop) as accepted:
            runner.verify(self.job())
            self.assertEqual(self.inspect(cap)["phase"], "queued")
            calls.verify.assert_not_called()
            self.step_status.assert_not_called()
            accepted.return_value = clear
            desk._arm(self.work, clear)
            runner.verify(self.job())
            calls.preflight.side_effect = lambda *_: setattr(accepted, "return_value", stop)
            runner.advance(self.job())
        self.assertEqual(self.inspect(cap)["phase"], "ready")
        calls.make_commit.assert_not_called()
        calls.push.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.query("SELECT id FROM request"), [])
        self.assertEqual(self.query("SELECT lease FROM release_queue"), [])

    def test_stop_after_final_beat_preserves_pr_reservation_for_readback(self):
        runner, calls, lease, cap = self.ready_runner()
        stop = desk.upstream.Accepted("e" * 40, True)
        reply = calls.beat.return_value
        with patch.object(desk.upstream, "accepted", return_value=None) as accepted:
            def beat(*args):
                accepted.return_value = stop
                return reply

            calls.beat.side_effect = beat
            runner.advance(self.job())
            self.assertEqual(self.inspect(cap)["phase"], "pr_pending")
            self.assertFalse(desk.status(self.work, self.now)["intake_armed"])
            self.assertIsNone(self.inspect(cap)["release"])
            calls.find_pr.return_value = 12345
            runner.advance(self.job())
        calls.beat.assert_called_once_with("beat", {"lease": lease})
        calls.create_pr.assert_not_called()
        calls.confirm_pr.assert_called_once()
        self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (lease, "submitted"))

    def test_checker_retry_cannot_revive_a_run_with_a_release_decision(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        self.assertTrue(self.transition(self.job(), "checking"))
        self.assertTrue(self.transition(self.job(), "blocked"))
        with desk._local_writer(self.work) as db:
            desk._queue_release(db, GAP, "other", None, self.now)
        with self.assertRaisesRegex(desk.DeskError, "without a release decision"):
            lifecycle.retry_check(self.work, run, 1, now=self.now)
        self.assertEqual((self.inspect(cap)["revision"], self.inspect(cap)["release"]), (1, "queued"))

    def test_issue_requires_exact_undispatched_generation_and_safe_run(self):
        lease, _ = self.grant()
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='lead_job'"), [])
        run = self.run_dir()
        alias = run.with_name("alias")
        alias.symlink_to(run, target_is_directory=True)
        for gap, token, path, base in (("L-meta-43", lease, run, BASE), (GAP, str(UUID(int=2)), run, BASE),
                                       (GAP, lease, self.work, BASE), (GAP, lease, alias, BASE),
                                       (GAP, lease, run, BASE[:7])):
            with self.subTest(gap=gap, path=path, base=base), self.assertRaises(desk.DeskError):
                lifecycle.issue(self.work, gap, token, path, base, now=self.now)
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='lead_job'"), [])
        cap = lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now)
        self.assertEqual(lifecycle.inventory(self.work, now=self.now)[0]["run"], str(run))
        self.assertEqual(len(urlsafe_b64decode(cap + "=")), 32)
        self.assertEqual(self.query("SELECT cap_hash FROM lead_job")[0][0], sha256(cap.encode()).digest())
        modes = self.work / "desk" / "completions"
        self.assertEqual(stat.S_IMODE(modes.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((modes / run.name).stat().st_mode), 0o600)
        self.assertEqual(lifecycle.mount_token(self.work, run), cap)
        self.assertEqual(lifecycle.issue(self.work, GAP, lease, run, BASE, now=self.now), cap)
        with self.assertRaisesRegex(desk.DeskError, "base"):
            lifecycle.issue(self.work, GAP, lease, run, "b" * 40, now=self.now)
        with self.assertRaisesRegex(desk.DeskError, "dispatched"):
            self.finish(cap)
        newer = self.run_dir("reprepared")
        rotated = lifecycle.issue(self.work, GAP, lease, newer, BASE, now=self.now)
        self.assertNotEqual(cap, rotated)
        self.assertEqual(lifecycle.mount_token(self.work, newer), rotated)
        with self.assertRaisesRegex(desk.DeskError, "unknown completion"):
            self.inspect(cap)
        with self.assertRaisesRegex(desk.DeskError, "no operator completion"):
            lifecycle.mount_token(self.work, run)
        self.ack(newer)
        with self.assertRaisesRegex(desk.DeskError, "undispatched"):
            lifecycle.issue(self.work, GAP, lease, newer, BASE, now=self.now)

    def test_remount_fails_closed_for_mismatched_or_unsafe_token(self):
        _, _, run, cap = self.issue()
        path = self.work / "desk" / "completions" / run.name
        path.write_text("a" * len(cap))
        with self.assertRaisesRegex(desk.DeskError, "does not match"):
            lifecycle.mount_token(self.work, run)
        path.write_text(cap)
        path.chmod(0o644)
        with self.assertRaisesRegex(desk.DeskError, "unsafe operator completion file"):
            lifecycle.mount_token(self.work, run)
        private = path.with_name("unbound")
        path.rename(private)
        private.chmod(0o600)
        path.symlink_to(private)
        with self.assertRaisesRegex(desk.DeskError, "private operator completion binding"):
            lifecycle.mount_token(self.work, run)

    def test_finish_at_each_level_queues_immediate_idempotent_release(self):
        for n, level in enumerate(("solid", "hard", "open"), 1):
            with self.subTest(level=level):
                gap = f"L-meta-{42+n}"
                lease, _ = self.grant(n, gap, level)
                run = self.run_dir(level)
                cap = lifecycle.issue(self.work, gap, lease, run, BASE, now=self.now)
                self.now += 100
                self.ack(run, gap)
                result = self.finish(cap)
                self.assertEqual((result["phase"], result["release"]), ("release", "queued"))
                self.assertNotIn("eligible_at", result)
                self.assertEqual(self.finish(cap), result)
                self.assertEqual(self.inspect(cap)["release"], "queued")
                self.assertEqual([tuple(row) for row in self.query("SELECT lease FROM release_queue")], [(lease,)])
                self.assertEqual(self.query("SELECT evidence FROM lead_job WHERE lease=?", lease)[0][0],
                                 "first unresolved premise")
                state = desk.status(self.work, self.now)
                self.assertFalse(state["intake_armed"])
                action = desk._schedule_plan(state, self.now).action
                self.assertEqual((action.command, action.gap, action.reason), ("release", gap, "missing_lemma"))

                def release(action, params):
                    self.assertEqual((action, params["lease"], params["reason"]),
                                     ("release", lease, "missing_lemma"))
                    return desk.Reply(200, None, json.dumps({"released": gap, "reason": "missing_lemma"}).encode())

                self.assertEqual(self.dispatch("release", release, gap=gap, reason="missing_lemma", program=None),
                                 (0, "released"))
                self.assertEqual(self.inspect(cap)["release"], "confirmed")

    def test_posted_hard_statement_that_does_not_elaborate_releases_immediately(self):
        _, _, _, cap = self.issue(level="hard")
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=1")
        result = self.finish(cap, "does_not_elaborate", "The exact posted statement has an unknown constant.")
        self.assertEqual(result["release"], "queued")
        self.assertNotIn("eligible_at", result)
        action = desk._schedule_plan(desk.status(self.work, self.now), self.now).action
        self.assertEqual((action.command, action.gap, action.reason), ("release", GAP, "does_not_elaborate"))

    def test_finish_while_beat_in_flight_then_release_and_reoffer(self):
        lease, _, run, cap = self.issue()
        for reason, evidence in (("submitted", "evidence"), ("reduced", "evidence"), ("exhausted", "evidence"),
                                 ("other", "\n "), ("other", "π" * 2048)):
            with self.subTest(reason=reason), self.assertRaises(desk.DeskError):
                self.finish(cap, reason, evidence)

        def beat(action, params):
            self.assertEqual((action, params["lease"]), ("beat", lease))
            self.assertEqual(self.finish(cap)["release"], "queued")
            self.assertEqual(len(self.query("SELECT 1 FROM request WHERE action='beat' AND outcome IS NULL")), 1)
            expiry = datetime.fromtimestamp(self.now + 3600, timezone.utc).isoformat()
            return desk.Reply(200, None, json.dumps({"lease": {"id": lease, "expires_at": expiry}}).encode())

        self.assertEqual(self.dispatch("beat", beat)[0], 0)
        self.assertEqual(self.finish(cap)["release"], "queued")
        with self.assertRaisesRegex(desk.DeskError, "different release"):
            self.finish(cap, evidence="conflicting evidence")

        def release(action, params):
            self.assertEqual((action, params["lease"], params["reason"]), ("release", lease, "missing_lemma"))
            self.assertEqual(self.finish(cap)["release"], "pending")
            self.assertEqual(self.query("SELECT * FROM release_queue"), [])
            return desk.Reply(200, None, json.dumps({"released": GAP, "reason": "missing_lemma"}).encode())

        self.assertEqual(self.dispatch("release", release, reason="missing_lemma", program=None), (0, "released"))
        self.assertEqual(lifecycle.mount_token(self.work, run), cap)
        self.assertEqual(self.finish(cap)["release"], "confirmed")
        replacement, _ = self.grant(2)
        new_run = self.run_dir("reoffer")
        with self.assertRaisesRegex(desk.DeskError, "another lease generation"):
            lifecycle.issue(self.work, GAP, replacement, run, BASE, now=self.now)
        new_cap = lifecycle.issue(self.work, GAP, replacement, new_run, BASE, now=self.now)
        self.ack(new_run)
        self.assertEqual(self.finish(cap)["release"], "confirmed")
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        self.assertEqual(self.inspect(new_cap)["phase"], "working")
        self.assertEqual(self.finish(new_cap, "other")["release"], "queued")
        self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (replacement, "other"))
        inventory = lifecycle.inventory(self.work, now=self.now)
        self.assertEqual([(row["run"], row["release"]) for row in inventory],
                         [(str(new_run), "queued"), (str(run), "confirmed")])

    def test_beat_loss_clears_queue_but_keeps_terminal_evidence(self):
        lease, _, _, cap = self.issue()

        def lost(action, params):
            self.assertEqual((action, params["lease"]), ("beat", lease))
            self.assertEqual(self.finish(cap)["release"], "queued")
            return desk.Reply(410, None, None)

        self.assertEqual(self.dispatch("beat", lost), (1, "gone"))
        result = self.finish(cap)
        self.assertTrue(result["stale"])
        self.assertEqual(result["release"], "not_queued")
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        self.assertEqual(self.query("SELECT evidence FROM lead_job WHERE lease=?", lease)[0][0],
                         "first unresolved premise")

    def test_candidate_is_snapshot_and_repair_advances_revision(self):
        lease, body, run, cap = self.issue()
        candidate = self.write_candidate(run)
        self.assertEqual(self.submit(cap)["revision"], 1)
        snapshot = self.job()
        self.assertEqual((snapshot["lease"], snapshot["receipt"], snapshot["source"], snapshot["base"]),
                         (lease, body, SOURCE, BASE))
        self.assertEqual(snapshot["submitted_at"], self.now)
        candidate.write_bytes(b"changed after handoff")
        self.assertEqual(self.submit(cap)["revision"], 1)
        self.assertEqual(self.job()["source"], SOURCE)
        for action in (lambda: self.submit(cap, data=candidate.read_bytes()), lambda: self.finish(cap)):
            with self.assertRaises(desk.DeskError):
                action()
        self.assertTrue(self.transition(snapshot, "checking"))
        self.assertFalse(self.transition(snapshot, "ready"))
        checked = self.job()
        secret_hash = sha256(cap.encode()).hexdigest()
        self.assertTrue(self.transition(checked, "repair", message=f"Obstruction {lease} {cap} {secret_hash}"))
        self.assertEqual(self.jobs(), [])
        diagnostic = self.inspect(cap)
        self.assertEqual(diagnostic["message"], "Obstruction [redacted] [redacted] [redacted]")
        self.assertFalse({"receipt", "lease", "cap_hash", "source", "evidence"} & diagnostic.keys())
        self.now += 1
        self.assertEqual(self.submit(cap, data=candidate.read_bytes())["revision"], 2)
        self.assertFalse(self.transition(snapshot, "checking"))  # phase matched, revision did not
        revision = self.job()
        self.assertEqual(revision["source"], b"changed after handoff")
        self.assertIsNone(revision["message"])
        self.now += 3600
        self.assertEqual(self.jobs(), [])
        self.assertFalse(self.transition(revision, "checking"))
        self.assertTrue(self.inspect(cap)["stale"])

    def test_candidate_refuses_unsafe_paths_files_and_manual_release(self):
        _, _, run, cap = self.issue()
        candidate = self.write_candidate(run)
        alias = candidate.with_name("alias.lean")
        alias.symlink_to(candidate)
        fifo = candidate.with_name("fifo.lean")
        os.mkfifo(fifo)
        executable = self.write_candidate(run, name="exec.lean")
        executable.chmod(0o700)
        self.write_candidate(run, b"x" * (512 * 1024 + 1), "large.lean")
        for name, data in (("../proof.lean", SOURCE), (str(candidate), SOURCE), (alias.name, SOURCE),
                           (fifo.name, SOURCE), (executable.name, SOURCE), ("large.lean", SOURCE),
                           (candidate.name, b"not the same file")):
            with self.subTest(name=name), self.assertRaises(desk.DeskError):
                self.submit(cap, name, data)
        original = run / "scratch"
        moved = run / "outside-scratch"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(desk.DeskError):
            self.submit(cap)
        original.unlink()
        moved.rename(original)
        self.assertEqual(self.inspect(cap)["revision"], 0)
        with desk._local_writer(self.work) as db:
            desk._queue_release(db, GAP, "out_of_time", None, self.now)
        with self.assertRaisesRegex(desk.DeskError, "release decision"):
            self.submit(cap)
        with self.assertRaisesRegex(desk.DeskError, "different release decision"):
            self.finish(cap)
        self.assertEqual(self.inspect(cap)["phase"], "working")

    def test_search_is_not_eligible_for_candidate_pipeline(self):
        _, _, run, cap = self.issue(search=True)
        self.write_candidate(run)
        with self.assertRaises(desk.DeskError):
            self.submit(cap)
        self.assertEqual(self.finish(cap)["release"], "queued")

    def test_snapshot_accepted_while_own_beat_holds_network_lock(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)

        def beat(action, params):
            self.assertEqual((action, params["lease"]), ("beat", lease))
            self.assertEqual(self.submit(cap)["phase"], "queued")
            self.assertEqual(self.job()["source"], SOURCE)
            expiry = datetime.fromtimestamp(self.now + 3600, timezone.utc).isoformat()
            return desk.Reply(200, None, json.dumps({"lease": {"id": lease, "expires_at": expiry}}).encode())

        self.assertEqual(self.dispatch("beat", beat)[0], 0)
        self.assertEqual(self.submit(cap)["revision"], 1)

    def test_pending_manual_release_fences_worker_cas(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        job = self.job()

        def release(action, params):
            self.assertEqual((action, params["lease"]), ("release", lease))
            self.assertEqual(self.inspect(cap)["release"], "pending")
            self.assertEqual(self.jobs(), [])
            self.assertFalse(self.transition(job, "checking"))
            return desk.Reply(200, None, json.dumps({"released": GAP, "reason": "other"}).encode())

        self.assertEqual(self.dispatch("release", release, reason="other", program=None), (0, "released"))

    def test_submitted_is_live_cas_and_atomic_with_exact_release(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        queued = self.job()
        self.assertFalse(lifecycle.submitted(self.work, queued, 3, now=self.now))
        self.assertTrue(self.transition(queued, "checking"))
        ready = {"base": BASE, "git_blob": "b" * 40}
        self.assertTrue(self.transition(self.job(), "ready", ready=ready))
        self.assertEqual(self.job()["ready"], ready)
        self.assertTrue(self.transition(self.job(), "push_pending", commit_sha="c" * 40))
        self.assertTrue(self.transition(self.job(), "pushed"))
        self.assertTrue(self.transition(self.job(), "pr_wait"))
        self.assertTrue(self.transition(self.job(), "pr_pending", pr=3))
        pending = self.job()
        self.assertFalse(lifecycle.submitted(self.work, pending, 4, now=self.now))
        with desk._local_writer(self.work) as db:
            db.execute("""CREATE TRIGGER fail_release BEFORE INSERT ON release_queue
                        BEGIN SELECT RAISE(ABORT, 'offline transaction fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "offline transaction fault"):
            lifecycle.submitted(self.work, pending, 3, now=self.now)
        self.assertEqual(self.inspect(cap)["phase"], "pr_pending")
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        with desk._local_writer(self.work) as db:
            db.execute("DROP TRIGGER fail_release")
        self.assertTrue(lifecycle.submitted(self.work, pending, 3, now=self.now))
        self.assertFalse(lifecycle.submitted(self.work, pending, 3, now=self.now))
        result = self.inspect(cap)
        self.assertEqual((result["phase"], result["pr"], result["release"]), ("submitted", 3, "queued"))
        self.assertEqual(self.query("SELECT lease,reason FROM release_queue")[0][:], (lease, "submitted"))
        self.assertEqual(self.jobs(), [])
