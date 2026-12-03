"""Offline tests using real lease journals, scratch files and injected desk replies."""
from argparse import Namespace
from base64 import urlsafe_b64decode
from concurrent.futures import Future
from contextlib import redirect_stdout
from datetime import datetime, timezone
import fcntl
from hashlib import sha1, sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import desk
import lifecycle
import lifecycle_runner
from lifecycle_runner import Runner, publisher
import prepare_grant
import test_desk


BASE = "a" * 40
GAP = "L-meta-42"
NOW = 1_700_000_000.0
SOURCE = "-- fixture π\r\ntheorem fixture : True := trivial\n".encode()


def alert_lines(text):
    pattern = Path(__file__).with_name("ops") / "ops-journal-alerts.ere"
    return subprocess.run(["grep", "-E", "-f", pattern], input=text, text=True, check=True,
                          capture_output=True).stdout.splitlines()


class ImmediatePool:
    def __init__(self, *_):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def submit(self, function, *args):
        future = Future()
        future.set_result(function(*args))
        return future


class Lifecycle(unittest.TestCase):
    def setUp(self):
        scratch = desk.WORK / "verify"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=scratch, prefix="lifecycle-test.")
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.auth = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff="offline lifecycle fixture",
                         worker_slots=5)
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

    def test_mounted_submit_ignores_evidence_without_ignoring_reason_or_wrong_bytes(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        path = Path(__file__).with_name("lead_tools.py")
        tools = {}
        def register(fn, *, name, description):
            self.assertNotIn(name, tools)
            tools[name] = fn
        session = {"tool": register}
        module = compile(path.read_bytes(), str(path), "exec")
        exec(module, session)
        name = session["mount_lead"](run, work=self.work)
        exec(module, session)
        self.assertEqual(session["mount_lead"](run, work=self.work), name)
        complete = tools[name]
        digest = sha256(SOURCE).hexdigest()
        args = dict(action="submit", filename="proof.lean", evidence="Narrative is not checked evidence.")
        with patch.object(lifecycle.time, "time", return_value=self.now):
            self.assertIn("reason is only for finish", complete(**args, sha256=digest, reason="submitted")["error"])
            self.assertIn("bytes do not match", complete(**args, sha256="0" * 64)["error"])
            self.assertEqual(self.inspect(cap)["revision"], 0)
            status = complete(**args, sha256=digest)
        self.assertEqual((status["phase"], status["revision"]), ("queued", 1))
        row, = self.query("SELECT source,source_sha,evidence FROM lead_job WHERE lease=?", lease)
        self.assertEqual(tuple(row), (SOURCE, digest, None))
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])

    def test_broad_alert_matcher_retains_events_without_taking_narrow_desk_io(self):
        accepted = [
            "host dispatch fault could not reconcile local ledger",
            "host lifecycle blocked L-meta-42",
            "host lifecycle runtime fault",
            "host lifecycle check-timeout L-meta-42 revision 1; release queued",
            "host lifecycle reconcile L-meta-42 push_pending: no ref",
            "host lifecycle repair L-meta-42",
            "host lifecycle stopped: verifier rotating",
            "host frontier alert: changed input",
            "host lifecycle final_beat_failed L-meta-42",
            "host provider error",
            "host upstream STOP",
            "host renewal at risk L-meta-42",
            "host lease expired L-meta-42",
            'host github feedback pending {"count":1}',
            'host repair pending {"pr":1}',
            "host request 1f00 uncertain; reconcile first",
        ]
        ignored = [
            "host lifecycle ready",
            'host lifecycle candidate-ready L-meta-42 {"run":"prepared","revision":1}',
            'host lifecycle converting L-meta-42 {"run":"prepared","revision":1}',
            "host lifecycle repair L-meta",
            "host invalid private file or state I/O failure; inspect status before acting",
            "host generic unrelated failure",
        ]
        self.assertEqual(alert_lines("\n".join(accepted + ignored) + "\n"), accepted)

    def test_freeze_using_explicit_prove_receipt_preserves_original_mode(self):
        _, body, run, cap = self.issue(kind='prove')
        self.write_candidate(run)
        self.submit(cap)
        job = self.job()
        self.assertEqual((job['phase'], job['source'], job['receipt']), ('queued', SOURCE, body))

    def publication_fence(self, gap):
        self.auth["legacy_fences"] = {"another": False, "leases": [], "publication_gaps": [gap]}
        (self.work / "authority.json").write_text(json.dumps(self.auth))

    def ready_runner(self, *, ready_only=False):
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
        if ready_only:
            self.assertEqual(self.inspect(cap)["phase"], "ready")
            return runner, calls, lease, cap
        runner.advance(self.job())
        runner.advance(self.job())
        self.assertEqual(self.inspect(cap)["phase"], "pr_wait")
        return runner, calls, lease, cap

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

    def test_waiting_publication_does_not_starve_later_ready_candidate(self):
        runner, _, _, _ = self.ready_runner()
        lease, _ = self.grant(2, "L-meta-43")
        run = self.run_dir("L-meta-43")
        cap = lifecycle.issue(self.work, "L-meta-43", lease, run, BASE, now=self.now)
        self.ack(run, "L-meta-43")
        self.write_candidate(run)
        self.submit(cap)
        second = next(job for job in self.jobs() if job["gap"] == "L-meta-43")
        self.assertTrue(self.transition(second, "checking"))
        self.assertTrue(self.transition({**second, "phase": "checking"}, "ready", ready={"git_blob": "f" * 40}))
        visited = []

        def tick(_):
            if len(visited) == 3:
                raise InterruptedError

        with (patch("lifecycle_runner.ThreadPoolExecutor", ImmediatePool),
              patch.object(runner, "advance", side_effect=lambda job: visited.append(job["gap"])),
              patch("lifecycle_runner.lifecycle.terminal_targets", return_value=[]),
              patch("lifecycle_runner.time.sleep", side_effect=tick),
              self.assertRaises(InterruptedError)):
            runner.run(2)
        self.assertEqual(visited, [GAP, "L-meta-43", GAP])

    def test_final_beat_reserves_normal_transport_spacing(self):
        runner, calls, lease, cap = self.ready_runner()
        self.dispatch("next", lambda *_: desk.Reply(200, None, b'{"gap":null}'), hard=False)
        sent = self.now

        def wait(seconds):
            self.assertEqual(seconds, desk.SPACING)
            with self.assertRaisesRegex(desk.DeskError, "another desk command"):
                with desk.writer(self.work):
                    self.fail("final-beat transport reservation was lost")
            self.now += seconds

        with patch("lifecycle_runner.time.sleep", side_effect=wait):
            runner.advance(self.job())
        self.assertEqual(self.now, sent + desk.SPACING)
        calls.beat.assert_called_once_with("beat", {"lease": lease})
        self.assertEqual(self.inspect(cap)["phase"], "submitted")

    def test_final_beat_does_not_hold_transport_through_server_backpressure(self):
        runner, calls, _, cap = self.ready_runner()
        self.dispatch("next", lambda *_: desk.Reply(429, None, b'{"retry_after_s":20}'), hard=False)
        with patch("lifecycle_runner.time.sleep") as wait:
            runner.advance(self.job())
        wait.assert_not_called()
        calls.beat.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "pr_wait")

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
        self.publication_fence(GAP + "0")  # A different exact gap must not fence this publication.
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

    def test_runner_does_not_reserve_push_for_previously_staged_fenced_gap(self):
        runner, calls, _, cap = self.ready_runner(ready_only=True)
        self.publication_fence(GAP)
        runner.advance(self.job())
        calls.make_commit.assert_not_called()
        calls.push.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "blocked")
        self.assertIsNone(self.query("SELECT commit_sha FROM lead_job")[0][0])

    def test_runner_does_not_reserve_pr_for_previously_pushed_fenced_gap(self):
        runner, calls, _, cap = self.ready_runner()
        self.publication_fence(GAP)
        runner.advance(self.job())
        calls.find_pr.assert_called_once()
        calls.beat.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "blocked")

    def test_runner_rechecks_publication_fence_after_final_beat(self):
        runner, calls, _, cap = self.ready_runner()
        reply = calls.beat.return_value

        def beat(*_):
            self.publication_fence(GAP)
            return reply

        calls.beat.side_effect = beat
        runner.advance(self.job())
        calls.beat.assert_called_once()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "blocked")

    def test_runner_can_confirm_preexisting_pr_for_fenced_gap(self):
        runner, calls, _, cap = self.ready_runner()
        self.publication_fence(GAP)
        calls.find_pr.return_value = 12345
        runner.advance(self.job())
        calls.beat.assert_not_called()
        calls.create_pr.assert_not_called()
        self.assertEqual(self.inspect(cap)["phase"], "submitted")

    def test_runner_restarts_after_uncertain_pr_without_reposting(self):
        runner, calls, _, cap = self.ready_runner()
        calls.create_pr.side_effect = OSError("reply lost")
        job = self.job()
        alerts = StringIO()
        with redirect_stdout(alerts):
            runner.advance(job)
        notice, = (line for line in alert_lines(alerts.getvalue()) if line.startswith("lifecycle reconcile "))
        domain, topic, gap, payload = notice.split(" ", 3)
        self.assertEqual((domain, topic, gap), ("lifecycle", "reconcile", GAP))
        self.assertEqual(json.loads(payload), {"run": Path(job["run"]).name, "revision": 1, "phase": "pr_pending"})
        self.assertEqual(self.inspect(cap)["phase"], "pr_pending")
        self.publication_fence(GAP)
        restarted = Runner(self.work, clock=lambda: self.now, transport=calls.beat, publish=calls)
        restarted.advance(self.job())
        repeated = StringIO()
        with redirect_stdout(repeated):
            restarted.advance(self.job())
        self.assertEqual(repeated.getvalue(), "")
        self.assertIsNone(self.inspect(cap)["release"])
        calls.find_pr.return_value = 12345
        restarted.advance(self.job())
        calls.create_pr.assert_called_once()
        calls.beat.assert_called_once()
        self.assertEqual(self.inspect(cap)["release"], "queued")

    def test_pr_wait_read_failure_retries_exact_job_without_holding_publication_slot(self):
        runner, calls, _, cap = self.ready_runner()
        gap = "L-meta-43"
        lease, _ = self.grant(2, gap)
        run = self.run_dir("other")
        other = lifecycle.issue(self.work, gap, lease, run, BASE, now=self.now)
        self.ack(run, gap)
        self.write_candidate(run)
        self.submit(other)
        queued = next(job for job in self.jobs() if job["gap"] == gap)
        self.assertTrue(self.transition(queued, "checking"))
        self.assertTrue(self.transition(dict(queued, phase="checking"), "ready", ready={"git_blob": "f" * 40}))
        calls.find_pr.side_effect = [publisher.ReadUnavailable("Exact upstream GET temporarily unavailable"), 12345]
        ticks = 0

        def tick(_):
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                status = self.inspect(cap)
                self.assertEqual(status["phase"], "pr_wait")
                self.assertIn("temporarily unavailable", status["message"])
            elif ticks == 2:
                self.assertEqual(self.inspect(other)["phase"], "pushed")
                self.now += lifecycle_runner.RECOVERY_INTERVAL - 1
            elif ticks == 3:
                self.assertEqual(calls.find_pr.call_count, 1)
                self.now += 1
            elif ticks == 4:
                self.assertEqual(self.inspect(cap)["phase"], "submitted")
                raise InterruptedError
            calls.create_pr.assert_not_called()
            calls.beat.assert_not_called()

        with (patch.object(lifecycle_runner, "ThreadPoolExecutor", ImmediatePool),
              patch.object(lifecycle_runner.time, "sleep", side_effect=tick),
              self.assertRaises(InterruptedError)):
            runner.run()
        self.assertEqual([call.args[1]["gap"] for call in calls.find_pr.call_args_list], [GAP, GAP])
        self.assertEqual(self.inspect(cap)["release"], "queued")
        calls.create_pr.assert_not_called()
        calls.beat.assert_not_called()

    def test_ready_preflight_read_failure_defers_only_exact_unreserved_push(self):
        runner, calls, _, cap = self.ready_runner(ready_only=True)
        gap = "L-meta-43"
        lease, _ = self.grant(2, gap)
        run = self.run_dir("other")
        other = lifecycle.issue(self.work, gap, lease, run, BASE, now=self.now)
        self.ack(run, gap)
        self.write_candidate(run)
        self.submit(other)
        queued = next(job for job in self.jobs() if job["gap"] == gap)
        self.assertTrue(self.transition(queued, "checking"))
        self.assertTrue(self.transition(dict(queued, phase="checking"), "ready", ready={"git_blob": "f" * 40}))
        calls.preflight.side_effect = [publisher.ReadUnavailable("Exact accepted fetch temporarily unavailable"),
                                       None, None]

        def push(_work, job, _commit, **_):
            if job["gap"] == GAP:
                raise publisher.ReadUnavailable("Failure after reserving the fork write")

        calls.push.side_effect = push
        ticks = 0

        def tick(_):
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                status = self.inspect(cap)
                self.assertEqual(status["phase"], "ready")
                self.assertIn("temporarily unavailable", status["message"])
                untouched = next(job for job in self.jobs() if job["gap"] == GAP)
                self.assertIsNone(untouched["commit_sha"])
                calls.make_commit.assert_not_called()
                calls.push.assert_not_called()
            elif ticks == 2:
                self.assertEqual(self.inspect(other)["phase"], "pushed")
                self.now += lifecycle_runner.RECOVERY_INTERVAL - 1
            elif ticks == 3:
                self.assertEqual(calls.push.call_count, 1)
                self.now += 1
            elif ticks == 4:
                raise InterruptedError

        with (patch.object(lifecycle_runner, "ThreadPoolExecutor", ImmediatePool),
              patch.object(lifecycle_runner.time, "sleep", side_effect=tick),
              self.assertRaises(InterruptedError)):
            runner.run()
        self.assertEqual([call.args[1]["gap"] for call in calls.push.call_args_list], [gap, GAP])
        pending = next(job for job in self.jobs() if job["gap"] == GAP)
        self.assertEqual(pending["phase"], "push_pending")
        self.assertIn("outcome uncertain", pending["message"])
        calls.find_push.return_value = False
        runner.advance(pending)
        calls.find_push.assert_called_once_with(self.work, pending, pending["commit_sha"])
        self.assertEqual(calls.push.call_count, 2)
        self.assertEqual(self.inspect(cap)["phase"], "push_pending")
        calls.create_pr.assert_not_called()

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
        alerts = StringIO()
        with redirect_stdout(alerts):
            runner.verify(self.job())
        notice, = alert_lines(alerts.getvalue())
        domain, topic, gap, payload = notice.split(" ", 3)
        self.assertEqual((domain, topic, gap), ("lifecycle", "check-timeout", GAP))
        self.assertEqual(json.loads(payload), {"run": run.name, "revision": 1})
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

    def test_cancel_active_check_reaps_only_owned_group_before_operator_repair(self):
        self._assert_scoped_check_cancel("repair")

    def test_terminal_monitor_reaps_only_the_original_checker_before_release(self):
        self._assert_scoped_check_cancel("terminal")

    def test_desk_loss_reaps_only_the_original_checker_without_a_release(self):
        self._assert_scoped_check_cancel("lost")

    def _research_and_ordinary_checks(self):
        # Reuse the scheduler's exact accepted checkout, receiver and named take.
        fixture = test_desk.DeskCommands()
        fixture.work, fixture.now, fixture.calls = self.work, self.now, []
        self.addCleanup(fixture.doCleanups)
        row, body = fixture.research_offer(42, fixture.research_repo())
        body["lease"]["expires_at"] = datetime.fromtimestamp(self.now + 60, timezone.utc).isoformat()
        fixture.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove", "gap": GAP, "have": "proof"},
             test_desk.reply(body)),
        ])
        lease = body["lease"]["id"]
        with patch.object(prepare_grant.own_publication, "find_open", return_value=None) as prior:
            result = prepare_grant.prepare_research(GAP, expected_lease=lease, work=self.work,
                                                    clock=lambda: self.now)
        prior.assert_called_once()
        self.assertEqual(result, {"state": "research-queued"})

        other_gap = "L-meta-43"
        other_lease, _ = self.grant(43, gap=other_gap)
        other_run = self.run_dir("ordinary")
        other_cap = lifecycle.issue(self.work, other_gap, other_lease, other_run, BASE, now=self.now)
        self.ack(other_run, gap=other_gap)
        self.write_candidate(other_run)
        self.submit(other_cap)
        for job in self.jobs():
            self.assertTrue(self.transition(job, "checking"))
        jobs = {job["lease"]: job for job in self.jobs()}
        research = jobs[lease]
        self.assertEqual((research["provenance"], research["revision"], research["source_sha"]),
                         ("research", 1, row["source_sha256"]))
        self.assertEqual([r["lease"] for r in self.query("SELECT lease FROM dispatched")], [other_lease])
        return research, jobs[other_lease]

    def test_historical_publication_read_recovery_requires_the_exact_research_binding(self):
        research, other = self._research_and_ordinary_checks()
        gap = json.loads(research["receipt"])["gap"]
        source = research["source"]
        ready = dict(base=research["base"], gap=research["gap"], mode="check", path=gap["file"],
                     verifier=research["base"], ready_at=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                     git_blob=sha1(b"blob %d\0" % len(source) + source).hexdigest(),
                     statement_sha256=sha256(gap["statement"].encode()).hexdigest(), validation="pinned-build")
        commit = "b" * 40
        self.assertTrue(self.transition(research, "ready", ready=ready))
        lease = research["lease"]
        self.assertTrue(self.transition({**research, "phase": "ready"}, "push_pending", commit_sha=commit))
        self.assertTrue(self.transition({**research, "phase": "push_pending"}, "pushed"))
        self.assertTrue(self.transition({**research, "phase": "pushed"}, "pr_wait"))
        self.assertTrue(self.transition({**research, "phase": "pr_wait"}, "blocked",
                                        message="GitHub GET: command failed (exit 1)"))
        marker = self.query("SELECT cap_hash FROM lead_job WHERE lease=?", lease)[0]["cap_hash"]
        exact = (self.work, Path(research["run"]), research["revision"], research["source_sha"], commit)

        with desk._local_writer(self.work) as db:
            db.execute("UPDATE lead_job SET cap_hash=? WHERE lease=?", (b"not bound", lease))
        with patch.object(publisher, "find_push", return_value=True) as read:
            with self.assertRaisesRegex(desk.DeskError, "live publication job"):
                lifecycle.reconcile_blocked_push(*exact, now=self.now)
            read.assert_not_called()
            self.assertEqual([job["lease"] for job in lifecycle.jobs(
                self.work, now=self.now, include_publication_read_blocks=True)], [other["lease"]])
            with desk._local_writer(self.work) as db:
                db.execute("UPDATE lead_job SET cap_hash=? WHERE lease=?", (marker, lease))
            blocked = next(job for job in lifecycle.jobs(self.work, now=self.now, include_publication_read_blocks=True)
                           if job["lease"] == lease)
            self.assertEqual((blocked["phase"], blocked["provenance"]), ("blocked", "research"))
            self.assertEqual(lifecycle.reconcile_blocked_push(*exact, now=self.now)["phase"], "pushed")
        read.assert_called_once()
        self.assertEqual([row["lease"] for row in self.query("SELECT lease FROM dispatched")], [other["lease"]])

    def test_terminal_research_check_waits_for_exact_reap_before_release(self):
        research, other = self._research_and_ordinary_checks()
        lease = research["lease"]
        runner = Runner(self.work, clock=lambda: self.now, transport=Mock())
        controls = {job["lease"]: (runner._check_identity(job), publisher.CheckControl(), None)
                    for job in (research, other)}
        target = next(t for t in lifecycle.terminal_targets(self.work, now=self.now) if t["lease"] == lease)
        self.assertFalse(lifecycle.apply_terminal(self.work, target | {"source_sha": "0" * 64},
                                                   owned_check=True, now=self.now))
        self.assertEqual(self.query("SELECT phase FROM lead_job WHERE lease=?", lease)[0][0], "checking")
        # A positive exact desk result fences the slot but does not queue a release yet.
        self.step_status.side_effect = lambda gap: gap == GAP
        self.assertTrue(desk.upstream.terminal_step(target["gap"]))
        self.assertFalse(lifecycle.apply_terminal(self.work, target, owned_check=True, now=self.now))
        runner._cancel_requested_checks(self.jobs(), controls, {})
        self.assertTrue(controls[lease][1].requested.is_set())
        self.assertFalse(controls[other["lease"]][1].requested.is_set())
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        runner._cancel_requested_checks(self.jobs(), {other["lease"]: controls[other["lease"]]}, {})
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        runner._cancel_requested_checks(self.jobs(), {other["lease"]: controls[other["lease"]]},
                                        {lease: controls[lease][0]})
        self.assertEqual([tuple(r) for r in self.query("SELECT lease,reason FROM release_queue")],
                         [(lease, "other")])
        self._assert_research_check_archive(research, "release")
        self.assertEqual(self.job()["lease"], other["lease"])
        self.assertEqual(self.job()["phase"], "checking")
        runner.transport.assert_not_called()

    def test_expired_research_check_reaps_without_recording_release(self):
        self._assert_ended_research_check("expired")

    def test_released_research_check_reaps_only_after_desk_acknowledgment(self):
        self._assert_ended_research_check("released")

    def _assert_ended_research_check(self, state):
        research, other = self._research_and_ordinary_checks()
        lease = research["lease"]
        runner = Runner(self.work, clock=lambda: self.now, transport=Mock())
        other_owned = (runner._check_identity(other), publisher.CheckControl(), None)
        identity = runner._check_identity(research)
        control = publisher.CheckControl()
        checking = {lease: (identity, control, None), other["lease"]: other_owned}
        reason = "other" if state == "released" else None
        if reason:
            with desk._local_writer(self.work) as db:
                desk._queue_release(db, GAP, reason, None, self.now)
            self.assertEqual(runner._cancel_ended_checks(set(), checking, {}, self.now), set())
            self.assertFalse(control.requested.is_set())
        with desk._local_writer(self.work) as db:
            db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor) VALUES(?,?,?,?,?,?,?)",
                       ("unknown-effect", "release" if reason else "beat",
                        GAP, lease, reason, self.now, self.now))
        self.assertEqual(lease in {job["lease"] for job in self.jobs()}, reason is None)
        self.assertEqual(runner._cancel_ended_checks(set(), checking, {}, self.now), set())
        self.assertFalse(control.requested.is_set())
        self.assertFalse(other_owned[1].requested.is_set())

        if state == "expired":
            self.now += 60
        else:
            with desk._local_writer(self.work) as db:
                request = db.execute("SELECT * FROM request WHERE id='unknown-effect'").fetchone()
                desk.finish(db, request,
                            test_desk.reply({"released": GAP, "reason": "other"}),
                            self.now, self.auth, self.now)
        self.assertNotIn(lease, {job["lease"] for job in self.jobs()})
        wrong_identity = (identity[0], identity[1], "0" * 64)
        self.assertEqual(runner._cancel_ended_checks(set(), checking | {lease: (wrong_identity, control, None)},
                                                     {}, self.now), set())
        self.assertFalse(control.requested.is_set())
        seen = runner._cancel_ended_checks(set(), checking, {}, self.now)
        self.assertEqual(seen, {(lease, state)})
        self.assertTrue(control.requested.is_set())
        self.assertFalse(other_owned[1].requested.is_set())
        del checking[lease]
        runner._cancel_ended_checks(seen, checking, {lease: wrong_identity}, self.now)
        self.assertEqual(self.query("SELECT phase FROM lead_job WHERE lease=?", lease)[0][0], "checking")
        runner._cancel_ended_checks(seen, checking, {lease: identity}, self.now)
        self._assert_research_check_archive(research, "blocked")
        self.assertEqual(self.query("SELECT closed FROM lease WHERE id=?", lease)[0][0],
                         "other" if state == "released" else None)
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        self.assertEqual((self.job()["lease"], self.job()["phase"]), (other["lease"], "checking"))
        runner.transport.assert_not_called()

    def _assert_research_check_archive(self, research, phase):
        lease = research["lease"]
        archived, = self.query("SELECT lease,revision,source,source_sha FROM lead_cancelled_check")
        self.assertEqual(tuple(archived), (lease, 1, research["source"], research["source_sha"]))
        self.assertEqual(self.query("SELECT phase FROM lead_job WHERE lease=?", lease)[0][0], phase)

    def _assert_scoped_check_cancel(self, route):
        lease, _, run, cap = self.issue()
        other_gap = "L-meta-43"
        other_lease, _ = self.grant(2, gap=other_gap)
        other_run = self.run_dir("other")
        other_cap = lifecycle.issue(self.work, other_gap, other_lease, other_run, BASE, now=self.now)
        self.ack(other_run, other_gap)
        for folder, token in ((run, cap), (other_run, other_cap)):
            self.write_candidate(folder)
            self.submit(token)
        (self.work / "proofs/.git").mkdir(parents=True)
        child = """
import fcntl, time, sys
from pathlib import Path
root = Path(sys.argv[1])
with (root / 'child.lock').open('ab') as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    print('checker child started', file=sys.stderr, flush=True)
    (root / 'started').touch()
    deadline = time.monotonic() + 10
    while not (root / 'exit').exists() and time.monotonic() < deadline:
        time.sleep(.02)
    raise SystemExit(17)
"""
        launcher = "import subprocess, sys; raise SystemExit(subprocess.call(sys.argv[1:]))"

        def sandbox(_work, _bwrap, _runtime, gap, *_):
            scope = run if gap == GAP else other_run
            return [sys.executable, "-B", "-c", launcher, sys.executable, "-B", "-c", child, str(scope)]

        def locked(scope):
            with (scope / "child.lock").open("ab") as fd:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False

        requested = False
        digest = sha256(SOURCE).hexdigest()
        deadline = time.monotonic() + 7
        probe_positive = False
        self.step_status.side_effect = lambda gap: probe_positive and gap == GAP
        runner = Runner(self.work, clock=lambda: self.now)

        def tick(_interval):
            nonlocal requested, probe_positive
            both_started = all((scope / "started").exists() for scope in (run, other_run))
            if route == "terminal" and both_started:
                probe_positive = True
                if self.inspect(cap)["phase"] == lifecycle.CHECK_CANCELLING:
                    self.assertEqual(self.query("SELECT * FROM release_queue"), [])
                    requested = True
            if route == "lost" and both_started and not requested:
                with desk._local_writer(self.work) as db:
                    desk.apply_reply(db, {"action": "beat", "lease": lease, "gap": GAP},
                                     desk.Reply(410, None, b""), self.now, self.auth, self.now)
                requested = True
            if route == "lost" and requested and not locked(run):
                self.assertTrue(locked(other_run))
                self.assertEqual(self.inspect(other_cap)["phase"], "checking")
                self.assertEqual(self.query("SELECT * FROM release_queue"), [])
                self.assertTrue(self.inspect(cap)["stale"])
                self.assertEqual(self.query("SELECT source FROM lead_job WHERE lease=?", lease)[0][0], SOURCE)
                (other_run / "exit").touch()
                raise InterruptedError
            if route == "repair" and not requested and both_started:
                before = next(job for job in self.jobs() if job["lease"] == lease)
                self.assertEqual(before["phase"], "checking")
                with self.assertRaisesRegex(desk.DeskError, "exact live active check"):
                    lifecycle.request_check_cancel(self.work, run, 1, "0" * 64, "failed sample", now=self.now)
                argv = ["lifecycle_runner.py", "cancel-check", str(run), "--revision", "1", "--sha256", digest,
                        "--evidence", "original lead found wrong sample"]
                out = StringIO()
                with (patch.object(desk, "WORK", self.work), patch.object(lifecycle.time, "time", return_value=self.now),
                      patch.object(sys, "argv", argv), redirect_stdout(out)):
                    lifecycle_runner.main()
                self.assertEqual(json.loads(out.getvalue())["phase"], lifecycle.CHECK_CANCELLING)
                self.assertTrue(locked(run))
                self.assertFalse(self.transition(before, "ready", ready={}))
                self.assertFalse(lifecycle.check_timed_out(self.work, before, "late", now=self.now))
                requested = True
            phase = self.inspect(cap)["phase"]
            if (route, phase) in (("terminal", "release"), ("repair", "repair")):
                self.assertFalse(locked(run))
                self.assertTrue(locked(other_run))
                self.assertEqual(self.inspect(other_cap)["phase"], "checking")
                log = self.work / "verify" / "lifecycle" / run.name / "1" / "check.log"
                self.assertIn("checker child started", log.read_text())
                self.assertIn("stopped by operator", log.read_text())
                archived, = self.query("SELECT lease,revision,source,source_sha FROM lead_cancelled_check")
                self.assertEqual(tuple(archived), (lease, 1, SOURCE, digest))
                if route == "terminal":
                    self.assertTrue(requested)
                    self.assertEqual([tuple(r) for r in self.query("SELECT lease,reason FROM release_queue")],
                                     [(lease, "other")])
                    self.assertIn("not_open", self.inspect(cap)["message"])
                    (other_run / "exit").touch()
                    raise InterruptedError
                self.assertIn("no checker verdict", self.inspect(cap)["message"])
                updated = SOURCE + b"\n-- corrected\n"
                self.write_candidate(run, updated)
                self.assertEqual(self.submit(cap, data=updated)["revision"], 2)
                self.assertEqual(self.query("SELECT * FROM release_queue"), [])
                (other_run / "exit").touch()
                raise InterruptedError
            if time.monotonic() >= deadline:
                for scope in (run, other_run):
                    (scope / "exit").touch()
                raise TimeoutError("owned check cancellation did not complete")
            time.sleep(.02)

        with (patch.object(publisher, "_sandbox_runtime", return_value=(None, None)),
              patch.object(publisher, "_prepare", side_effect=lambda _w, _a, job, *_: (BASE, job["gap"], None, None)),
              patch.object(publisher, "_sandbox", side_effect=sandbox),
              patch.object(lifecycle_runner, "monotonic", side_effect=lambda: time.monotonic() * 10000),
              patch.object(lifecycle_runner, "time", Mock(sleep=tick)),
              self.assertRaises(InterruptedError)):
            runner.run(2)

    def test_restart_without_owned_attempt_leaves_cancel_pending_without_replay(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        self.assertTrue(self.transition(self.job(), "checking"))
        digest = sha256(SOURCE).hexdigest()
        lifecycle.request_check_cancel(self.work, run, 1, digest, "original lead found invalid bytes", now=self.now)
        calls = Mock(spec=publisher)
        with (patch.object(lifecycle_runner, "time", Mock(sleep=Mock(side_effect=InterruptedError))),
              self.assertRaises(InterruptedError)):
            Runner(self.work, clock=lambda: self.now, publish=calls).run(2)
        self.assertEqual(self.inspect(cap)["phase"], lifecycle.CHECK_CANCELLING)
        self.assertEqual(self.job()["source"], SOURCE)
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        incident, = self.query("SELECT run,revision,source_sha,state,incident FROM runner_check_custody")
        self.assertEqual(tuple(incident), (str(run), 1, digest, None, 1))
        calls.verify.assert_not_called()
        calls.make_commit.assert_not_called()
        calls.push.assert_not_called()

    def _write_checker_custody(self, runner, job, **fields):
        attempt = runner.stage(job) / "attempt.example"
        attempt.mkdir(parents=True, exist_ok=True)
        unit = "pnp-trusted-checker-" + "a" * 32 + ".service"
        record = dict(unit=unit, boot_id="595bbf8c-7abd-4ac9-bdcf-de2f114995cc",
                      source_sha256=job["source_sha"], owner_invocation="c" * 32, attempt=attempt.name,
                      memory_bytes=12 * (1 << 30), swap_bytes=0,
                      cgroup=f"/user.slice/pnp-heavy-checkers.slice/{unit}") | fields
        journal = attempt / "check-unit.json"
        journal.write_text(json.dumps(record))
        return journal

    def _restart_checker_once(self, runner):
        with (patch.object(lifecycle_runner, "time", Mock(sleep=Mock(side_effect=InterruptedError))),
              self.assertRaises(InterruptedError)):
            runner.run()

    def test_cancellation_crash_before_the_checker_launch_resumes_without_a_verdict(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)

        class InterruptedRunner(BaseException):
            pass

        def interrupt(job, _control):
            lifecycle.request_check_cancel(self.work, run, job["revision"], job["source_sha"],
                                           "known candidate defect", now=self.now)
            raise InterruptedRunner

        with (patch.object(runner, "_verify_with_custody", side_effect=interrupt),
              self.assertRaises(InterruptedRunner)):
            runner.verify(self.job(), publisher.CheckControl())
        self.assertEqual(self.inspect(cap)["phase"], lifecycle.CHECK_CANCELLING)
        self._restart_checker_once(Runner(self.work, clock=lambda: self.now, publish=calls))
        self.assertEqual(self.inspect(cap)["phase"], "repair")
        self.assertIn("no checker verdict", self.inspect(cap)["message"])
        archived, = self.query("SELECT source FROM lead_cancelled_check")
        self.assertEqual(archived["source"], SOURCE)
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        calls.verify.assert_not_called()

    def test_cancellation_crash_after_managed_start_requires_exact_unit_reaping(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        boot = lifecycle_runner.BOOT_ID.read_text().strip()

        class InterruptedRunner(BaseException):
            pass

        def exit_after_launch(_work, job, _stage, _control):
            self._write_checker_custody(runner, job, status="pending", boot_id=boot)
            target, = lifecycle.terminal_targets(self.work, now=self.now)
            self.assertFalse(lifecycle.apply_terminal(self.work, target, owned_check=True, now=self.now))
            raise InterruptedRunner

        calls.verify.side_effect = exit_after_launch
        with self.assertRaises(InterruptedRunner):
            runner.verify(self.job(), publisher.CheckControl(resources=(12 * (1 << 30), 0)))
        restarted_calls = Mock(spec=publisher)
        restarted = Runner(self.work, clock=lambda: self.now, publish=restarted_calls)
        self._restart_checker_once(restarted)
        self.assertEqual(self.inspect(cap)["phase"], lifecycle.CHECK_CANCELLING)
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        self.assertEqual(self.query("SELECT incident FROM runner_check_custody")[0]["incident"], 1)

        # Natural, durably reaped exit racing cancellation is sufficient;
        # no checker verdict is replayed and no PID lookup is needed.
        self._write_checker_custody(restarted, self.job(), status="reaped", outcome="exited", fault=None, boot_id=boot)
        self._restart_checker_once(restarted)
        self.assertEqual(self.inspect(cap)["phase"], "release")
        self.assertEqual([tuple(r) for r in self.query("SELECT lease,reason FROM release_queue")], [(lease, "other")])
        archived, = self.query("SELECT source FROM lead_cancelled_check")
        self.assertEqual(archived["source"], SOURCE)
        restarted_calls.verify.assert_not_called()
        restarted_calls.push.assert_not_called()

    def test_restart_finishes_exact_durably_reaped_cancellation_without_replaying(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        self.assertTrue(self.transition(self.job(), "checking"))
        checking = self.job()
        target, = lifecycle.terminal_targets(self.work, now=self.now)
        self.assertFalse(lifecycle.apply_terminal(self.work, target, owned_check=True, now=self.now))
        self.assertEqual(self.inspect(cap)["phase"], lifecycle.CHECK_CANCELLING)
        calls = Mock(spec=publisher)
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        fields = dict(status="reaped", outcome="cancelled", fault=None)
        self._write_checker_custody(runner, checking, **(fields | {"source_sha256": "f" * 64}))
        self._restart_checker_once(runner)
        self.assertEqual(self.inspect(cap)["phase"], lifecycle.CHECK_CANCELLING)
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])

        journal = self._write_checker_custody(runner, checking, **fields)
        record = journal.read_bytes()
        self._restart_checker_once(runner)
        self.assertEqual(journal.read_bytes(), record)
        self.assertEqual(self.inspect(cap)["phase"], "release")
        self.assertEqual([tuple(r) for r in self.query("SELECT lease,reason FROM release_queue")], [(lease, "other")])
        archived, = self.query("SELECT lease,revision,source,source_sha FROM lead_cancelled_check")
        self.assertEqual(tuple(archived), (lease, 1, SOURCE, checking["source_sha"]))
        calls.verify.assert_not_called()
        calls.push.assert_not_called()

    def test_reboot_converts_pending_custody_to_exact_no_verdict_without_global_fence(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        self.assertTrue(self.transition(self.job(), "checking"))
        checking = self.job()
        other_gap = "L-meta-43"
        other_lease, _ = self.grant(2, gap=other_gap)
        other_run = self.run_dir("other")
        other_cap = lifecycle.issue(self.work, other_gap, other_lease, other_run, BASE, now=self.now)
        self.ack(other_run, other_gap)
        self.write_candidate(other_run)
        self.submit(other_cap)
        calls = Mock(spec=publisher)
        calls.verify.side_effect = publisher.Rejected("fixture checker rejected")
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self._write_checker_custody(runner, checking, status="pending", boot_id=boot)
        self._restart_checker_once(runner)
        self.assertEqual(self.inspect(cap)["phase"], "checking")
        self.assertEqual(self.inspect(other_cap)["phase"], "queued")
        calls.verify.assert_not_called()

        old_boot = ("f" if boot[0] == "0" else "0") + boot[1:]
        journal = self._write_checker_custody(runner, checking, status="pending", boot_id=old_boot)
        record = journal.read_bytes()
        self._restart_checker_once(runner)
        self.assertEqual(journal.read_bytes(), record)
        self.assertEqual(self.inspect(cap)["phase"], "blocked")
        self.assertIn("no verdict", self.inspect(cap)["message"])
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        calls.verify.assert_called_once()
        self.assertEqual(calls.verify.call_args.args[1]["run"], str(other_run))

    def _assert_resource_fault_wins_over_terminal_cancel(self, *, restart):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        self.assertTrue(self.transition(self.job(), "checking"))
        checking = self.job()
        target, = lifecycle.terminal_targets(self.work, now=self.now)
        self.assertFalse(lifecycle.apply_terminal(self.work, target, owned_check=True, now=self.now))
        cancelling = self.job()
        self.assertEqual(cancelling["phase"], lifecycle.CHECK_CANCELLING)
        message = "Verifier resource limit: memory OOM; exact candidate retained."
        self.assertFalse(lifecycle.block_check_fault(
            self.work, dict(checking, source_sha="f" * 64), message, now=self.now))
        calls = Mock(spec=publisher)
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        if restart:
            self._write_checker_custody(runner, checking, status="reaped", outcome="fault", fault=message)
            self._restart_checker_once(runner)
            calls.verify.assert_not_called()
        else:
            def fault(_work, job, _stage, control):
                self.assertEqual(job["source"], SOURCE)
                control.faulted = True
                raise publisher.PublishError(message)

            calls.verify.side_effect = fault
            runner.verify(checking, publisher.CheckControl())
            calls.verify.assert_called_once()
        self.assertEqual(self.inspect(cap)["phase"], "blocked")
        self.assertEqual(self.inspect(cap)["message"], message)
        self.assertFalse(lifecycle.finish_check_cancel(self.work, cancelling, now=self.now))
        self.assertFalse(lifecycle.apply_terminal(self.work, target, owned_check=False, now=self.now))
        self.assertEqual(lifecycle.terminal_targets(self.work, now=self.now), [])
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        (source, digest), = self.query("SELECT source, source_sha FROM lead_job")
        self.assertEqual((source, digest), (SOURCE, sha256(SOURCE).hexdigest()))
        result = lifecycle.retry_check(self.work, run, checking["revision"], now=self.now)
        self.assertEqual((result["phase"], result["revision"]), ("queued", checking["revision"] + 1))
        self.assertEqual(self.job()["source"], SOURCE)

    def test_resource_fault_fences_terminal_cancel_and_retains_frozen_revision(self):
        self._assert_resource_fault_wins_over_terminal_cancel(restart=False)

    def test_reaped_resource_fault_recovered_before_stock_runner_admission(self):
        self._assert_resource_fault_wins_over_terminal_cancel(restart=True)

    def test_checker_retry_replays_frozen_bytes_and_measures_new_attempt(self):
        _, _, run, cap = self.issue()
        candidate = self.write_candidate(run)
        self.submit(cap)
        calls = Mock(spec=publisher)
        calls.verify.side_effect = publisher.PublishError("verifier is incompatible")
        runner = Runner(self.work, clock=lambda: self.now, publish=calls)
        alerts = StringIO()
        with redirect_stdout(alerts):
            runner.verify(self.job())
        notice, = alert_lines(alerts.getvalue())
        domain, topic, gap, payload = notice.split(" ", 3)
        self.assertEqual((domain, topic, gap), ("lifecycle", "blocked", GAP))
        self.assertEqual(json.loads(payload), {"run": run.name, "revision": 1})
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

        def verify(work, job, stage, _control):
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

    def test_working_terminal_survey_keeps_unknown_and_rechecks_exact_generation(self):
        lease, _, run, cap = self.issue()
        seen = Event()
        positive = Event()

        def observe(_gap):
            result = positive.is_set()
            seen.set()
            return result

        self.step_status.side_effect = observe
        runner = Runner(self.work, clock=lambda: self.now,
                        transport=lambda *_: self.fail("monitor took desk transport"))
        deadline = time.monotonic() + 3

        def tick(_interval):
            if self.inspect(cap)["phase"] == "release":
                self.assertEqual([tuple(r) for r in self.query("SELECT lease,reason FROM release_queue")],
                                 [(lease, "other")])
                raise InterruptedError
            self.assertLess(time.monotonic(), deadline)
            if seen.is_set():
                self.assertIsNone(self.inspect(cap)["release"])
                positive.set()
            time.sleep(.02)

        out = StringIO()
        with (patch.object(lifecycle_runner, "time", Mock(sleep=tick)),
              patch.object(lifecycle_runner, "monotonic", side_effect=lambda: time.monotonic() * 10000),
              redirect_stdout(out), self.assertRaises(InterruptedError)):
            runner.run()
        notice, = alert_lines(out.getvalue())
        self.assertIn(f'"generation":"{sha256(lease.encode()).hexdigest()}"', notice)
        self.assertIn(f'"run":"{run.name}","revision":0', notice)
        self.assertNotIn(lease, notice)

    def test_terminal_rejects_late_result_after_candidate_change_pending_effect_or_reoffer(self):
        lease, _, run, cap = self.issue()
        old, = lifecycle.terminal_targets(self.work, now=self.now)
        self.write_candidate(run)
        self.submit(cap)
        self.assertFalse(lifecycle.apply_terminal(self.work, old, owned_check=False, now=self.now))
        current, = lifecycle.terminal_targets(self.work, now=self.now)
        with desk._local_writer(self.work) as db:
            db.execute("INSERT INTO request(id,action,gap,lease,sent,floor) VALUES(?,?,?,?,?,?)",
                       ("unknown-beat", "beat", GAP, lease, self.now, self.now))
        self.assertFalse(lifecycle.apply_terminal(self.work, current, owned_check=False, now=self.now))
        self.assertEqual(lifecycle.terminal_targets(self.work, now=self.now), [])
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE request SET outcome='renewed' WHERE id='unknown-beat'")
        self.assertTrue(self.transition(self.job(), "ready", ready={}))
        self.assertTrue(self.transition(self.job(), "push_pending", commit_sha=BASE))
        self.assertFalse(lifecycle.apply_terminal(self.work, current, owned_check=False, now=self.now))
        with desk._local_writer(self.work) as db:
            desk.apply_reply(db, {"action": "beat", "lease": lease, "gap": GAP},
                             desk.Reply(410, None, b""), self.now, self.auth, self.now)
        replacement, _ = self.grant(2)
        next_run = self.run_dir("replacement")
        next_cap = lifecycle.issue(self.work, GAP, replacement, next_run, BASE, now=self.now)
        self.ack(next_run)
        self.assertFalse(lifecycle.apply_terminal(self.work, current, owned_check=False, now=self.now))
        self.assertEqual(self.inspect(next_cap)["phase"], "working")
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
        self.assertEqual([(r["lease"], s) for r, s, _ in lifecycle.ended_dispatches(self.work, now=self.now)],
                         [(lease, "lost")])

    def test_grant_end_distinguishes_expiry_from_confirmed_release(self):
        lease, _, _, cap = self.issue()
        self.finish(cap)
        future = self.now + 3601
        expired, = lifecycle.ended_dispatches(self.work, now=future)
        self.assertEqual(expired[1], "expired")
        self.assertIn("not a release acknowledgment", expired[2])
        with desk._local_writer(self.work) as db:
            desk.apply_reply(db, {"action": "release", "lease": lease, "gap": GAP, "reason": "missing_lemma"},
                             desk.Reply(200, None, json.dumps({"released": GAP, "reason": "missing_lemma"})),
                             self.now, self.auth, self.now)
        released, = lifecycle.ended_dispatches(self.work, now=future)
        self.assertEqual((released[0]["lease"], released[1]), (lease, "released"))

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
            queued, = self.query("SELECT lease,reason,program FROM release_queue")
            self.assertEqual(tuple(queued), (lease, "missing_lemma", None))
            return desk.Reply(200, None, json.dumps({"released": GAP, "reason": "missing_lemma"}).encode())

        self.assertEqual(self.dispatch("release", release, reason="missing_lemma", program=None), (0, "released"))
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])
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
        lease, body, run, cap = self.issue(kind="refute")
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
        runner = Runner(self.work, clock=lambda: self.now)
        notices = StringIO()
        with redirect_stdout(notices):
            self.assertTrue(runner.change(checked, "repair", message=f"Obstruction {lease} {cap} {secret_hash}"))
            self.assertFalse(runner.change(checked, "repair", message="duplicate obsolete event"))
        prefix = f"lifecycle repair {GAP} "
        self.assertTrue(notices.getvalue().startswith(prefix))
        self.assertEqual(json.loads(notices.getvalue()[len(prefix):]), {"run": run.name, "revision": 1})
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

    def test_replace_queued_cli_preserves_old_frozen_bytes_and_invalidates_old_claim(self):
        lease, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        old_job = self.job()
        old_sha = old_job["source_sha"]
        corrected = SOURCE + b"\n-- corrected\n"
        candidate = self.write_candidate(run, corrected)
        new_sha = sha256(corrected).hexdigest()
        with self.assertRaisesRegex(desk.DeskError, "exact still-queued"):
            lifecycle.replace_queued(self.work, run, 1, "0" * 64, candidate.name, new_sha, now=self.now)
        self.assertEqual(self.job()["source"], SOURCE)

        argv = ["lifecycle_runner.py", "replace-queued", str(run), "--revision", "1", "--sha256", old_sha,
                "--filename", candidate.name, "--replacement-sha256", new_sha]
        out = StringIO()
        with (patch.object(desk, "WORK", self.work), patch.object(lifecycle.time, "time", return_value=self.now),
              patch.object(sys, "argv", argv), redirect_stdout(out)):
            lifecycle_runner.main()
        response = json.loads(out.getvalue())
        self.assertEqual((response["phase"], response["revision"]), ("queued", 2))
        self.assertFalse({"lease", "cap_hash", "receipt", "source"} & response.keys())
        candidate.unlink()
        new_job = self.job()
        self.assertEqual((new_job["revision"], new_job["source_sha"], new_job["source"]), (2, new_sha, corrected))
        self.assertFalse(self.transition(old_job, "checking"))
        self.assertTrue(self.transition(new_job, "checking"))
        history = self.query("""SELECT lease,revision,source,source_sha,replacement_sha
            FROM lead_superseded_candidate""")
        self.assertEqual([tuple(row) for row in history], [(lease, 1, SOURCE, old_sha, new_sha)])

    def test_replace_queued_loses_race_to_exact_checker_claim(self):
        _, _, run, cap = self.issue()
        self.write_candidate(run)
        self.submit(cap)
        old_job = self.job()
        corrected = SOURCE + b"\n-- corrected\n"
        self.write_candidate(run, corrected)
        snapshot = lifecycle._snapshot

        def claim_during_snapshot(work, path, name):
            self.assertTrue(self.transition(old_job, "checking"))
            return snapshot(work, path, name)

        with (patch.object(lifecycle, "_snapshot", side_effect=claim_during_snapshot),
              self.assertRaisesRegex(desk.DeskError, "exact still-queued")):
            lifecycle.replace_queued(self.work, run, 1, old_job["source_sha"], "proof.lean",
                                     sha256(corrected).hexdigest(), now=self.now)
        current = self.job()
        self.assertEqual((current["phase"], current["revision"], current["source"]), ("checking", 1, SOURCE))
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='lead_superseded_candidate'"), [])
        self.assertEqual(self.query("SELECT * FROM release_queue"), [])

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
        with self.assertRaisesRegex(desk.DeskError, "ordinary check/refute"):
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
