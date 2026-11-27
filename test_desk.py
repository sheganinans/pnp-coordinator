"""Offline command-flow tests. Every invocation injects a transport and a clock."""
from concurrent.futures import Future
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import formatdate
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

import desk


def receipt(n):
    stem = f"L_meta_{n}"
    return {"gap": {"id": f"L-meta-{n}", "file": f"lean/PEqualNP/Outside/{stem}.lean",
                    "module": f"PEqualNP.Outside.{stem}", "imports": [], "statement": "True",
                    "context": "A sketched proof", "dead": ["old idea"]},
            "lease": {"id": str(UUID(int=n)), "expires_at": "2030-01-01T00:00:00Z",
                      "renew": f"/desk/beat?lease={UUID(int=n)}"}, "shard": 1, "shards": 3}


def reply(data=None, status=200, retry=None):
    return desk.Reply(status, retry, json.dumps(data).encode())


class StopSchedule(BaseException):
    """End an offline schedule after its scripted sleep checkpoints."""


class DeskCommands(unittest.TestCase):
    def setUp(self):
        scratch = desk.WORK / "intake-dev"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.now = 1_700_000_000.0
        self.calls = []
        self.authorize()

    def file(self, name, data):
        path = self.work / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def authorize(self, **fields):
        data = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff="confirmed offline fixture")
        return self.file("authority.json", data | fields)

    def cmd(self, *args, response=None, code=0, sleep=None):
        def transport(action, params):
            self.assertIsNotNone(response, "unexpected transport call")
            self.calls.append((action, params.copy()))
            if isinstance(response, BaseException):
                raise response
            return response() if callable(response) else response

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = desk.main(args, work=self.work, clock=lambda: self.now, transport=transport,
                               sleep=self.fail if sleep is None else sleep)
        self.assertEqual(actual, code, (out.getvalue(), err.getvalue()))
        for _, params in self.calls:
            if "lease" in params:
                self.assertNotIn(params["lease"], out.getvalue() + err.getvalue())
        return out.getvalue().strip()

    def status(self):
        return json.loads(self.cmd("status"))

    def advance(self):
        self.now = max(self.now, self.status()["not_before"])

    def assert_timing(self, turn_at, not_before):
        state = self.status()
        self.assertEqual((state["turn_at"], state["not_before"], state["wait_seconds"]),
                         (turn_at, not_before, max(0, not_before - self.now)))

    def acquire(self, n, *options):
        self.advance()
        self.cmd("next", *options, response=reply(receipt(n)))
        return f"L-meta-{n}"

    def two_live_leases(self, *, hard_first=False):
        beats = []
        if hard_first:
            data = receipt(1)
            data["gap"]["level"] = "hard"
            self.cmd("next", "--hard", response=reply(data))
        else:
            self.acquire(1)
        self.acquire(2)
        for n in (1, 2):
            self.now = max(self.now, self.status()["turn_at"])
            self.cmd("beat", f"L-meta-{n}", response=reply({"lease": receipt(n)["lease"]}))
            beats.append(self.now)
        self.advance()
        return beats

    def run_schedule(self, *, jumps, requests, before_arm=None, ordinary_only=True, arm=True):
        jumps, requests = iter(jumps), iter(requests)
        starting = True

        def sleep(seconds):
            nonlocal starting
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 2)
            if starting:
                self.assertFalse(self.status()["intake_armed"])
                if before_arm is not None:
                    before_arm()
                if arm:
                    self.cmd("arm")
                    self.assertTrue(self.status()["intake_armed"])
                starting = False
                return
            when = next(jumps, None)
            if when is None:
                raise StopSchedule
            self.assertGreater(when, self.now)
            self.now = when

        def transport(action, params):
            if starting:
                self.assertNotEqual(action, "next", "intake before first arm")
            observed = (self.now, action, params)
            expected = next(requests, None)
            self.assertIsNotNone(expected, f"unexpected scheduler request: {observed}")
            self.assertEqual(observed, expected[:3])
            response = expected[3]
            self.calls.append((action, params.copy()))
            if isinstance(response, BaseException):
                raise response
            return response() if callable(response) else response

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(StopSchedule):
            desk.main(["schedule", *(["--ordinary-only"] if ordinary_only else [])],
                      work=self.work, clock=lambda: self.now, transport=transport, sleep=sleep)
        self.assertIsNone(next(requests, None), "scheduler skipped an expected request")
        log = out.getvalue() + err.getvalue()
        self.assertIn("scheduler ready", log)
        for _, params in self.calls:
            if "lease" in params:
                self.assertNotIn(params["lease"], log)
        return log

    def test_drain_survives_scheduler_restart_without_blocking_held_lease_turnover(self):
        gap = self.acquire(1)
        self.cmd("arm")
        self.cmd("drain")
        self.assertTrue(self.status()["intake_armed"])
        self.assertTrue(self.status()["intake_draining"])
        self.assertEqual(self.status()["intake"]["blocker"], "draining")
        self.advance()
        self.cmd("next", code=2)
        self.cmd("next", "--hard", code=2)
        lease = receipt(1)["lease"]
        self.cmd("beat", gap, response=reply({"lease": lease}))
        renewal = self.now + 2 * desk.BEAT_INTERVAL
        release_at = renewal + desk.SPACING + 1
        sleeps = iter((renewal, release_at))

        def sleep(_seconds):
            self.assertTrue(self.status()["intake_armed"])
            point = next(sleeps, None)
            if point is None:
                raise StopSchedule
            self.now = point
            if point == release_at:
                self.cmd("queue-release", gap, "other")

        calls = []

        def transport(action, params):
            calls.append(action)
            self.assertEqual(params["lease"], lease["id"])
            self.assertIn(action, ("beat", "release"))
            return reply({"lease": lease} if action == "beat" else {"released": gap, "reason": "other"})

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(StopSchedule):
            desk.main(["schedule"], work=self.work, clock=lambda: self.now, transport=transport, sleep=sleep)
        self.assertEqual(calls, ["beat", "release"])
        self.assertEqual(self.status()["active"], [])
        self.cmd("undrain")
        self.advance()
        self.assertIsNone(self.status()["intake"]["blocker"])


    def evidence(self, item, **fields):
        data = {"request": item["id"], "action": item["action"], "gap": item["gap"],
                "lease": None, "handle": desk.HANDLE, "observed_at": self.now,
                "outcome": "reply", "source": "private correlated desk confirmation"}
        return str(self.file("confirmation.json", data | fields))

    def proof_repo(self):
        base = self.work / "proofs"
        base.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", base, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                stderr=subprocess.DEVNULL, text=True).strip()

        git("init", "-q", "--object-format=sha1", "--template=")
        return base, git

    def named_proof_repo(self):
        # Exercise actual local ref/tree reads without submitting a fetch.
        for name, value in (("refresh", None), ("available", False)):
            stub = patch.object(desk.upstream, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        base, git = self.proof_repo()
        git("commit", "--allow-empty", "-qm", "initial accepted pin")
        git("update-ref", desk.upstream.UPSTREAM_REF, "HEAD")
        return base, git

    def named_review(self, *, pin="e" * 40, note=17):
        return {"desk_version": "d" * 64, "note": note, "premise": "Check the two-gate premise.", "proof_pin": pin}

    def test_stop_uses_only_accepted_root_and_preserves_queued_release(self):
        gap = self.acquire(1)
        self.advance()
        base, git = self.proof_repo()
        (base / "nested").mkdir()
        (base / "nested" / "STOP").touch()
        git("add", "nested/STOP")
        git("commit", "-qm", "nested")
        git("update-ref", desk.upstream.UPSTREAM_REF, "HEAD")
        (base / "STOP").write_text("untrusted note\n")
        git("add", "STOP")
        git("commit", "-qm", "root")
        self.assertIsNone(self.status()["upstream_stop"], "HEAD and nested entries are not the accepted root notice")
        stopped = git("rev-parse", "HEAD")
        git("update-ref", desk.upstream.UPSTREAM_REF, stopped)
        self.assertEqual(self.status()["upstream_stop"], stopped)

        with patch.object(desk.upstream, "refresh", return_value=None):
            self.cmd("next", code=2)
            self.cmd("beat", gap, code=2)
            self.cmd("dispatched", gap, code=2)
            self.cmd("arm", code=2)
        self.assertEqual([call[0] for call in self.calls], ["next"])
        self.assertEqual(self.status()["intake"]["blocker"], "upstream_stop")
        self.assertEqual(self.status()["undispatched"], [gap])

        self.cmd("queue-release", gap, "other")
        result = reply({"released": gap, "reason": "other"})
        log = self.run_schedule(jumps=[], arm=False, requests=[
            (self.now, "release", {"lease": receipt(1)["lease"]["id"], "reason": "other"}, result)])
        self.assertIn(f"upstream STOP {stopped}", log)
        self.assertIn(f"release released {gap}", log)
        self.assertNotIn("untrusted note", log)
        self.assertEqual(self.status()["active"], [])

        git("rm", "-q", "STOP")
        git("commit", "-qm", "resume")
        clear = git("rev-parse", "HEAD")
        git("update-ref", desk.upstream.UPSTREAM_REF, clear)
        with patch.object(desk.upstream, "refresh", return_value=None):
            self.cmd("arm", code=2)
            self.cmd("next", code=2)
        self.assertEqual(self.status()["upstream_stop"], stopped)
        with patch.object(desk.upstream, "refresh", return_value=desk.upstream.Accepted(clear, False)):
            self.cmd("arm")
        self.assertTrue(self.status()["intake_armed"])
        self.assertIsNone(self.status()["upstream_stop"])

    def test_empty_scheduler_checks_upstream_before_first_intake_outside_desk_lock(self):
        stopped = desk.upstream.Accepted("e" * 40, True)
        refreshed = []

        def refresh(work):
            with desk.writer(work) as db:
                self.assertEqual(list(db.execute("SELECT id FROM request")), [])
            refreshed.append(work)
            return stopped if len(refreshed) > 1 else None  # Initial arm succeeds; first eligible next cannot send.

        def submit(fn, *args):
            future = Future()
            future.set_result(fn(*args))
            return future

        with (patch.object(desk.upstream, "available", return_value=True),
              patch.object(desk.upstream, "refresh", side_effect=refresh),
              patch.object(desk.ThreadPoolExecutor, "submit", side_effect=submit)):
            log = self.run_schedule(jumps=[self.now + 1], requests=[])
        self.assertEqual(refreshed, [self.work, self.work])
        self.assertEqual(self.calls, [])
        self.assertIn(f"upstream STOP {stopped.sha}", log)
        self.assertFalse(self.status()["intake_armed"])

    def test_scheduler_sends_queued_release_while_stop_refresh_is_in_flight(self):
        gap = self.acquire(1)
        self.advance()
        refreshing = Future()
        sleeps = 0

        def sleep(_delay):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                self.cmd("arm")
            elif sleeps == 2:
                self.cmd("queue-release", gap, "other")
            else:
                raise StopSchedule

        def send(action, params):
            self.assertFalse(refreshing.done())
            self.calls.append((action, params.copy()))
            return reply({"released": gap, "reason": "other"})

        with (patch.object(desk.upstream, "available", return_value=True),
              patch.object(desk.upstream, "refresh", return_value=None) as refresh,
              patch.object(desk.ThreadPoolExecutor, "submit", return_value=refreshing) as submit,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(StopSchedule)):
            desk.main(["schedule"], work=self.work, clock=lambda: self.now, transport=send, sleep=sleep)
        submit.assert_called_once_with(refresh, self.work)
        self.assertEqual([call[0] for call in self.calls], ["next", "release"])
        self.assertEqual(self.status()["active"], [])

    def test_read_only_step_probe_confirms_only_matching_not_open(self):
        gap = self.acquire(1)
        before = self.status()
        def body(gap, state, status=b"200"):
            return json.dumps({"gap": gap, "state": state}).encode() + b"\n" + status

        for output, terminal in (
                (body(gap, "not_open"), True), (body("L-meta-2", "not_open"), False),
                (body(gap, "leased"), False), (body(gap, "open"), False), (body(gap, "future_state"), False),
                (body(gap, "not_open", b"302"), False), (b"broken\n200", False),
                (b" " * desk.upstream.STEP_LIMIT + body(gap, "not_open"), False),
                (subprocess.TimeoutExpired("curl", 10), False), (OSError("unavailable"), False)):
            with (self.subTest(output=repr(output)[:80]),
                  patch.object(desk.upstream.shutil, "which", return_value="/fixture/curl"),
                  patch.object(desk.upstream.subprocess, "check_output") as request):
                if isinstance(output, BaseException):
                    request.side_effect = output
                else:
                    request.return_value = output
                self.assertEqual(desk.upstream.terminal_step(gap), terminal)
                argv = request.call_args.args[0]
                self.assertEqual(argv[-1], "https://pequalnp.com/desk/step")
                self.assertIn("--get", argv)
                self.assertEqual(argv[argv.index("--data-urlencode") + 1], f"gap={gap}")
                self.assertNotIn(receipt(1)["lease"]["id"], str(request.call_args))
        self.assertEqual(self.status(), before)

    def test_manual_check_step_exits_and_never_takes_a_desk_turn(self):
        gap = self.acquire(1)
        before = self.status()
        with (patch.object(desk.upstream, "refresh", return_value=None) as refresh,
              patch.object(desk.upstream, "terminal_step", return_value=True) as step):
            self.cmd("check-step", "invalid/gap", code=2)
            step.assert_not_called()
            refresh.assert_not_called()
            self.cmd("check-step", gap, code=3)
            step.assert_called_once_with(gap)
            step.return_value = False
            self.cmd("check-step", gap)
            self.assertEqual(self.status(), before)
            step.reset_mock()
            stopped = desk.upstream.Accepted("a" * 40, True)
            refresh.return_value = stopped
            self.cmd("check-step", gap, code=120)
            step.assert_not_called()
        after = self.status()
        self.assertEqual(after["upstream_stop"], stopped.sha)
        for field in ("active", "turn_at", "not_before", "pending", "queued_releases"):
            self.assertEqual(after[field], before[field])
        self.assertEqual([call[0] for call in self.calls], ["next"])

    def test_standby_and_invalid_authority_never_send(self):
        auth = self.work / "authority.json"
        auth.unlink()
        self.assertIn("standby", self.status()["authority"])
        self.cmd("next", code=2)
        self.cmd("schedule", code=2)
        self.cmd("beat", "L-meta-1", code=2)
        self.cmd("release", "L-meta-1", "other", code=2)
        self.assertFalse((self.work / "desk").exists())
        for fields in ({"handle": "other"}, {"not_before": float("nan")}, {"retired": ["bad-id"]}, {"handoff": ""}):
            self.authorize(**fields)
            self.cmd("next", code=2)
            self.cmd("status")
        self.authorize().chmod(0o644)
        self.cmd("next", code=2)
        self.authorize(not_before=self.now + 9)
        self.assert_timing(self.now + 9, self.now + 9)
        self.cmd("next", code=2)
        self.assertEqual(self.calls, [])

    def test_five_distinct_grants_and_full_private_receipt(self):
        for n in range(1, 6):
            self.acquire(n, "--hard")
            action, params = self.calls[-1]
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE, "hard": "1"} |
                                                ({"another": "1"} if n > 1 else {})))
        self.advance()
        self.cmd("next", code=2)
        self.assertEqual(len(self.calls), 5)
        for n in range(1, 6):
            path = Path(self.cmd("receipt", f"L-meta-{n}"))
            self.assertEqual(json.loads(path.read_bytes()), receipt(n))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(str(UUID(int=n)), str(self.status()))
        self.assertEqual((self.work / "desk").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.work / "desk/state.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_dispatched_is_local_idempotent_and_specific_to_the_lease(self):
        first, second = [self.acquire(n) for n in (1, 2)]
        self.cmd("arm")
        state = self.status()
        self.assertCountEqual(state["undispatched"], [first, second])
        self.assertGreater(state["wait_seconds"], 0)
        for _ in range(2):
            self.cmd("dispatched", first)
            self.assertEqual(self.status(), state | {"undispatched": [second]})

        def reconcile():
            self.assertEqual(self.status()["undispatched"], [second])

        self.run_schedule(jumps=[], requests=[], before_arm=reconcile)
        self.assertEqual(self.status(), state | {"undispatched": [second]})

        self.advance()
        self.cmd("release", first, "other", response=reply({"released": first, "reason": "other"}))
        self.cmd("dispatched", first, code=2)
        self.assertEqual(self.status()["undispatched"], [second])
        self.advance()
        regrant = receipt(1) | {"lease": receipt(3)["lease"]}
        self.cmd("next", response=reply(regrant))
        self.assertCountEqual(self.status()["undispatched"], [first, second])
        self.cmd("dispatched", first)
        self.assertEqual(self.status()["undispatched"], [second])
        self.assertEqual([action for action, _ in self.calls], ["next", "next", "release", "next"])

    def test_retired_and_conflicting_receipt_identity_remain_pending(self):
        self.acquire(1)
        for kind in ("reused", "duplicate_gap", "prior", "file", "module"):
            with self.subTest(kind=kind):
                self.advance()
                data = receipt(2)
                if kind == "reused":
                    data["lease"]["id"] = receipt(1)["lease"]["id"]
                elif kind == "duplicate_gap":
                    data["gap"] = receipt(1)["gap"]
                elif kind == "prior":
                    self.authorize(retired=[data["lease"]["id"]])
                else:
                    self.authorize()
                    data["gap"][kind] = receipt(1)["gap"][kind]
                self.cmd("next", response=reply(data), code=2)
                item, = self.status()["pending"]
                self.cmd("recover", item["id"], code=2)
                self.advance()
                self.cmd("next", code=2)
                self.assertEqual([r["gap"] for r in self.status()["active"]], ["L-meta-1"])
                evidence = self.evidence(item, outcome="not_applied")
                self.cmd("recover", item["id"], "--evidence", evidence)
                self.cmd("recover", item["id"], code=2)

    def test_replayed_assignment_is_not_a_second_worker(self):
        self.acquire(1)
        self.advance()
        data = receipt(1) | {"retry_after_s": 601}
        self.assertEqual(self.cmd("next", response=reply(data, retry="15"), code=1), "already_held")
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual([r["gap"] for r in state["active"]], ["L-meta-1"])
        self.assert_timing(self.now + 5, self.now + 15)
        self.cmd("next", code=2)

    def test_http_headers_do_not_extend_transport_or_next_floors(self):
        start = self.now
        gap = "L-meta-1"

        def grant():
            self.now = start + 3
            return reply(receipt(1), retry="241")

        self.cmd("next", response=grant)
        self.assert_timing(start + 8, start + 18)
        self.now = start + 7
        self.cmd("beat", gap, code=2)
        self.now = start + 8
        self.cmd("beat", gap, response=reply(status=429, retry=formatdate(start + 480, usegmt=True)), code=1)
        self.assert_timing(start + 13, start + 18)
        self.assertFalse(self.status()["pending"])
        self.authorize(not_before=start + 15)
        self.assert_timing(start + 15, start + 18)

        def release():
            self.now = start + 16
            return reply({"released": gap, "reason": "other"}, retry="900")

        self.cmd("release", gap, "other", response=release)
        self.assert_timing(start + 21, start + 21)
        self.now = start + 20
        self.cmd("next", code=2)
        self.advance()
        self.assertEqual(self.cmd("next", response=reply(status=429, retry="900"), code=1), "rate_limited")
        self.assert_timing(self.now + 5, self.now + 15)
        self.advance()
        self.assertEqual(self.cmd("next", response=reply({"retry_after_s": 600}, status=429, retry="1"),
                                  code=1), "rate_limited")
        self.assert_timing(self.now + 5, self.now + 60)

    def test_manual_next_uses_only_exact_numeric_backlog_signal(self):
        for signal, delay in ((300, 15), (600, 60), (600.0, 60), ("600", 15), (True, 15), (601, 15), (None, 15)):
            with self.subTest(signal=signal):
                self.advance()
                options = ("--hard",) if delay == 60 else ()
                empty = reply({"gap": None, "retry_after_s": signal}, retry="900")
                self.assertEqual(self.cmd("next", *options, response=empty, code=1), f"empty ({delay}-second poll)")
                self.assert_timing(self.now + 5, self.now + delay)
                self.now += delay - 1
                self.cmd("next", *options, code=2)

    def test_schedule_sustains_15_second_empty_cadence(self):
        empty = reply({"gap": None, "retry_after_s": 300})
        slots = [self.now + 15 * i for i in range(5)]
        log = self.run_schedule(
            jumps=[checkpoint for slot in slots[1:] for checkpoint in (slot - 1, slot)],
            requests=[(slot, "next", {"handle": desk.HANDLE}, empty) for slot in slots],
        )
        self.assertEqual(
            [line for line in log.splitlines() if line.startswith("empty")],
            ["empty (15-second poll)"] * len(slots),
        )
        self.assertNotIn("intake cadence reverted", log)
        self.assertEqual(self.status()["wait_seconds"], 15)

    def test_paired_schedule_keeps_15_second_cadence_across_hard_empty_replies(self):
        base = self.now
        empty = reply({"gap": None, "retry_after_s": 300})
        params = {"handle": desk.HANDLE}
        log = self.run_schedule(
            ordinary_only=False, jumps=[base + n for n in (14, 15, 29, 30, 44, 45)],
            requests=[
                (base, "next", params, empty),
                (base + 15, "next", params | {"hard": "1"}, empty),
                (base + 30, "next", params, empty),
                (base + 45, "next", params | {"hard": "1"}, reply(receipt(1))),
            ],
        )
        self.assertEqual(log.splitlines().count("empty (15-second poll)"), 3)
        self.assertNotIn("intake cadence reverted", log)
        self.assertEqual(self.status()["undispatched"], ["L-meta-1"])

    def test_hard_timeout_requires_exact_reconciliation_not_quarantine(self):
        base = self.now
        params = {"handle": desk.HANDLE}
        self.run_schedule(
            ordinary_only=False, jumps=[base + 15, base + 30, base + 45],
            requests=[
                (base, "next", params, reply({"gap": None, "retry_after_s": 300})),
                (base + 15, "next", params | {"hard": "1"}, TimeoutError()),
            ],
        )
        state = self.status()
        item, = state["pending"]
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.assertFalse(state.get("quarantined_intake"))
        self.now += desk.REQUEST_TIMEOUT
        self.cmd("quarantine-next", item["id"], code=2)
        self.assertEqual(len(self.calls), 2)

    def test_unclassified_legacy_timeout_cannot_enter_quarantine(self):
        rid = "1" * 24
        with desk.writer(self.work) as db, db:
            db.execute("INSERT INTO request(id,action,sent,floor) VALUES (?,'next',?,?)",
                       (rid, self.now, self.now))
        self.now += desk.REQUEST_TIMEOUT
        self.cmd("quarantine-next", rid, code=2)
        state = self.status()
        self.assertFalse(state.get("quarantined_intake"))
        self.assertEqual([row["id"] for row in state["pending"]], [rid])

    def test_named_replaces_the_next_ordinary_slot_and_binds_only_its_generation(self):
        _, git = self.named_proof_repo()
        start = self.now
        gap = "L-meta-7"
        review = self.named_review(pin=git("rev-parse", "HEAD"))
        empty = reply({"gap": None})
        plain = {"handle": desk.HANDLE}
        named = plain | {"gap": gap}
        another = plain | {"another": "1"}

        def checkpoints():
            # A nomination after ordinary intake cannot replace its hard companion.
            intent = desk.queue_named(self.work, gap, review, self.now)
            self.assertEqual(desk.queue_named(self.work, gap, review, self.now), intent)
            with self.assertRaisesRegex(desk.DeskError, "different named intake"):
                desk.queue_named(self.work, "L-meta-8", review, self.now)
            self.assertEqual(desk.named_history(self.work)[0]["state"], "queued")
            yield from (start + 14, start + 15, start + 29, start + 30, start + 45, start + 60)

        def grant_named():
            pending, = self.status()["pending"]
            intent, = desk.named_history(self.work)
            self.assertEqual((pending["action"], pending["gap"]), ("next", gap))
            self.assertEqual((intent["gap"], intent["state"], intent["review"]), (gap, "pending", review))
            return reply(receipt(7))

        self.run_schedule(
            ordinary_only=False, jumps=checkpoints(),
            requests=[(start, "next", plain, empty),
                      (start + 15, "next", plain | {"hard": "1"}, empty),
                      (start + 30, "next", named, grant_named),
                      (start + 45, "next", another | {"hard": "1"}, empty),
                      (start + 60, "next", another, empty)],
        )
        intent, = desk.named_history(self.work, gap, 1)
        self.assertEqual((intent["state"], intent["outcome"], intent["observed_gap"]),
                         ("resolved", f"grant {gap}", gap))
        self.assertEqual(self.status()["undispatched"], [gap])
        token = receipt(7)["lease"]["id"]
        self.assertEqual(desk.named_review_for_lease(self.work, token), review)
        self.assertNotIn(token, json.dumps(intent))
        self.cmd("release", gap, "other", response=reply({"released": gap, "reason": "other"}))
        self.assertIsNone(desk.named_review_for_lease(self.work, token))
        self.advance()
        ordinary_grant = receipt(7) | {"lease": receipt(8)["lease"]}
        self.cmd("next", response=reply(ordinary_grant))
        self.assertIsNone(desk.named_review_for_lease(self.work, ordinary_grant["lease"]["id"]))

    def test_named_skips_exact_accepted_file_not_an_unaccepted_pr_or_reduction(self):
        base, git = self.named_proof_repo()
        review = self.named_review(pin=git("rev-parse", "HEAD"))
        start = self.now
        first, second = "L-meta-2", "L-meta-3"
        desk.queue_named(self.work, first, review, start)

        def commit_paths(*paths):
            for path in paths:
                file = base / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("-- fixture proof\n")
            git("add", *paths)
            git("commit", "-qm", "fixture paths")

        commit_paths(receipt(2)["gap"]["file"], "lean/PEqualNP/Outside/R_meta_3.lean",
                     "lean/PEqualNP/Outside/L_meta_30.lean")
        git("update-ref", desk.upstream.UPSTREAM_REF, "HEAD")
        commit_paths(receipt(3)["gap"]["file"])
        git("update-ref", "refs/pull/42/head", "HEAD")

        def checkpoints():
            intent, = desk.named_history(self.work, first)
            self.assertEqual((intent["state"], intent["outcome"]), ("skipped", "accepted_proof"))
            desk.queue_named(self.work, second, review, self.now)
            yield start + 15

        plain = {"handle": desk.HANDLE}
        self.run_schedule(
            jumps=checkpoints(),
            requests=[(start, "next", plain, reply({"gap": None})),
                      (start + 15, "next", plain | {"gap": second}, reply(receipt(3)))],
        )
        self.assertEqual(self.status()["undispatched"], [second])
        self.assertEqual([x["gap"] for x in desk.named_history(self.work)], [second, first])

    def test_wrong_named_grant_stays_captured_and_requires_exact_inactivity(self):
        _, git = self.named_proof_repo()
        start = self.now
        gap = "L-meta-4"
        wrong = receipt(5)
        wrong_gap, wrong_token = wrong["gap"]["id"], wrong["lease"]["id"]
        review = self.named_review(pin=git("rev-parse", "HEAD"))
        desk.queue_named(self.work, gap, review, start)
        plain = {"handle": desk.HANDLE}
        log = self.run_schedule(
            jumps=[start + 15, start + 60],
            requests=[(start, "next", plain | {"gap": gap}, reply(wrong))],
        )
        self.assertIn("named next granted a different gap", log)
        self.assertNotIn(wrong_token, log)
        state = self.status()
        self.assertEqual((state["active"], state["undispatched"]), ([], []))
        item, = state["pending"]
        self.assertEqual((item["gap"], item["action"], item["status"]), (gap, "next", 200))
        intent, = desk.named_history(self.work)
        self.assertEqual((intent["state"], intent["outcome"], intent["observed_gap"]),
                         ("pending", "mismatched_grant", wrong_gap))
        self.assertNotIn(wrong_token, json.dumps(intent))
        self.assertIsNone(desk.named_review_for_lease(self.work, wrong_token))
        with self.assertRaisesRegex(desk.DeskError, "reconcile pending named intake"):
            desk.queue_named(self.work, gap, review, self.now)

        self.cmd("recover", item["id"], code=2)
        for fields in ({"outcome": "not_applied"},
                       {"status": 200, "body": wrong},
                       {"status": 200, "body": receipt(4)},
                       {"outcome": "inactive", "affected_lease": wrong_token, "affected_gap": gap},
                       {"outcome": "inactive", "affected_lease": receipt(4)["lease"]["id"],
                        "affected_gap": wrong_gap}):
            self.cmd("recover", item["id"], "--evidence", self.evidence(item, **fields), code=2)
        self.assertEqual(self.status()["pending"], [item])
        evidence = self.evidence(item, outcome="inactive", affected_lease=wrong_token, affected_gap=wrong_gap)
        self.cmd("recover", item["id"], "--evidence", evidence)
        intent, = desk.named_history(self.work)
        self.assertEqual((intent["state"], intent["outcome"], intent["observed_gap"]),
                         ("resolved", "inactive", wrong_gap))
        self.run_schedule(jumps=[], requests=[(self.now, "next", plain, reply({"gap": None}))])
        self.assertEqual(len(self.calls), 2)

    def test_named_unavailable_stale_and_now_held_do_not_block_ordinary_intake(self):
        plain, empty = {"handle": desk.HANDLE}, reply({"gap": None})
        review = self.named_review()
        desk.queue_named(self.work, "L-meta-2", review, self.now)
        self.run_schedule(jumps=[], requests=[(self.now, "next", plain, empty)])
        self.advance()
        desk.queue_named(self.work, "L-meta-3", review, self.now)
        self.now += desk.NAMED_REVIEW_MAX_AGE
        self.run_schedule(jumps=[], requests=[(self.now, "next", plain, empty)])
        self.advance()
        desk.queue_named(self.work, "L-meta-4", review, self.now)
        self.acquire(4)  # Manual next does not consume named intent.
        self.assertEqual(desk.named_history(self.work)[0]["state"], "queued")
        self.advance()
        self.run_schedule(jumps=[], requests=[(self.now, "next", plain | {"another": "1"}, empty)])
        self.assertEqual([x["outcome"] for x in desk.named_history(self.work)],
                         ["already_held", "review_expired", "git_unavailable"])

    def test_local_release_queued_during_named_probe_takes_transport_first(self):
        first = self.acquire(1)
        self.advance()
        _, git = self.named_proof_repo()
        start = self.now
        gap = "L-meta-2"
        desk.queue_named(self.work, gap, self.named_review(pin=git("rev-parse", "HEAD")), start)
        real_lookup = desk.upstream.pinned_proof_blobs
        release_queued = False

        def lookup(*args):
            nonlocal release_queued
            if not release_queued:
                self.cmd("queue-release", first, "other")
                release_queued = True
            return real_lookup(*args)

        with patch.object(desk.upstream, "pinned_proof_blobs", side_effect=lookup):
            self.run_schedule(
                jumps=[start + desk.SPACING],
                requests=[(start, "release", {"lease": receipt(1)["lease"]["id"], "reason": "other"},
                           reply({"released": first, "reason": "other"})),
                          (start + desk.SPACING, "next", {"handle": desk.HANDLE, "gap": gap},
                           reply(receipt(2)))],
            )
        self.assertEqual(self.status()["undispatched"], [gap])

    def test_stop_appearing_during_named_probe_cancels_without_sending(self):
        base, git = self.named_proof_repo()
        gap = "L-meta-3"
        review = self.named_review(pin=git("rev-parse", "HEAD"))
        desk.queue_named(self.work, gap, review, self.now)
        real_lookup = desk.upstream.pinned_proof_blobs

        def lookup(*args):
            blobs = real_lookup(*args)
            (base / "STOP").touch()
            git("add", "STOP")
            git("commit", "-qm", "accepted root STOP")
            git("update-ref", desk.upstream.UPSTREAM_REF, "HEAD")
            return blobs

        with patch.object(desk.upstream, "pinned_proof_blobs", side_effect=lookup):
            log = self.run_schedule(jumps=[], requests=[])
        intent, = desk.named_history(self.work)
        self.assertEqual((intent["state"], intent["outcome"]), ("skipped", "upstream_stop"))
        self.assertEqual(self.status()["intake"]["blocker"], "upstream_stop")
        self.assertIn(f"upstream STOP {git('rev-parse', 'HEAD')}", log)
        self.assertEqual(self.calls, [])

    def test_named_queue_validates_exact_review_and_replaces_only_expired_intent(self):
        gap = "L-meta-2"
        review = self.named_review()
        for fields in ({"note": True}, {"note": 0}, {"desk_version": "g" * 64}, {"proof_pin": "e" * 41},
                       {"premise": "x" * 513}, {"premise": "line\nbreak"}, {"premise": str(UUID(int=1))},
                       {"receipt_path": "/private"}):
            with self.subTest(fields=fields), self.assertRaisesRegex(desk.DeskError, "invalid named intake review"):
                desk.queue_named(self.work, gap, review | fields, self.now)
        self.assertEqual(desk.named_history(self.work), [])
        first = desk.queue_named(self.work, gap, review, self.now)
        self.now += desk.NAMED_REVIEW_MAX_AGE
        next_review = review | {"note": 18}
        second = desk.queue_named(self.work, gap, next_review, self.now)
        self.assertGreater(second, first)
        new, old = desk.named_history(self.work, gap)
        self.assertEqual((new["state"], new["review"]), ("queued", next_review))
        self.assertEqual((old["state"], old["outcome"], old["review"]), ("skipped", "review_expired", review))

    def test_paired_schedule_skips_hard_if_ordinary_fills_fifth_slot(self):
        for n in range(1, 5):
            self.acquire(n)
        self.advance()
        start = self.now

        def checkpoints():
            yield start + 5
            self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")
            self.cmd("disarm")
            self.cmd("release", "L-meta-5", "missing_lemma",
                     response=reply({"released": "L-meta-5", "reason": "missing_lemma"}))
            self.cmd("arm")
            yield start + 14
            yield start + 15

        ordinary = {"handle": desk.HANDLE, "another": "1"}
        self.run_schedule(
            ordinary_only=False, jumps=checkpoints(),
            requests=[(start, "next", ordinary, reply(receipt(5))),
                      (start + 15, "next", ordinary, reply(receipt(6)))],
        )

    def test_legacy_hard_release_precedes_due_beat_and_repeated_backlog_polls(self):
        first_beat, second_beat = self.two_live_leases(hard_first=True)
        first, second = "L-meta-1", "L-meta-2"
        start = second_beat + desk.BEAT_INTERVAL
        self.now = start - 1
        backlog = reply({"gap": None, "retry_after_s": 600, "checker": {"queued": 424}}, retry="700")
        self.assertEqual(self.cmd("next", response=backlog, code=1), "empty (60-second poll)")
        self.assert_timing(start + 4, start + 59)
        self.cmd("queue-release", first, "exhausted", "--program", "A" * 64)
        self.cmd("queue-release", first, "exhausted", "--program", "a" * 64)
        self.cmd("queue-release", first, "other", code=2)
        # A queued decision persists across upgrades; its old deadline no longer applies.
        with desk._local_writer(self.work) as db:
            if "eligible" not in {row["name"] for row in db.execute("PRAGMA table_info(release_queue)")}:
                db.execute("ALTER TABLE release_queue ADD COLUMN eligible REAL NOT NULL DEFAULT 0")
            db.execute("UPDATE release_queue SET eligible=?", (start + 600,))
            db.execute("UPDATE request SET floor=? WHERE action='next'", (start + 700,))
        self.now = start
        self.assertEqual(self.status()["queued_releases"], [{"gap": first, "reason": "exhausted"}])
        self.assert_timing(start + 4, start + 59)
        self.assertEqual(self.status()["active"][0]["beat"], first_beat)

        def at_first_sleep():
            self.assertEqual(self.calls[-1][0], "release")
            self.assertEqual(self.status()["queued_releases"], [])
            self.assert_timing(start + 5, start + 59)

        ordinary = {"handle": desk.HANDLE, "another": "1"}
        hard = ordinary | {"hard": "1"}
        no_telemetry = reply({"gap": None, "retry_after_s": 600})
        standard = reply({"gap": None, "retry_after_s": 300}, status=201, retry="900")
        log = self.run_schedule(
            before_arm=at_first_sleep, ordinary_only=False,
            jumps=[start + n for n in (4, 5, 58, 59, 118, 119, 178, 179, 193, 194)],
            requests=[
                (start, "release", {"lease": str(UUID(int=1)), "reason": "exhausted", "program": "a" * 64},
                 reply({"released": first, "reason": "exhausted", "retry_after_s": 600}, retry="900")),
                (start + 5, "beat", {"lease": str(UUID(int=2))},
                 reply({"lease": receipt(2)["lease"], "retry_after_s": 600})),
                (start + 59, "next", ordinary, backlog),
                (start + 119, "next", hard, no_telemetry),
                (start + 179, "next", ordinary, standard),
                (start + 194, "next", hard, standard),
            ],
        )
        self.assertIn(f"release released {first}", log)
        self.assertEqual([line for line in log.splitlines() if line.startswith("empty")],
                         ["empty (60-second poll)"] * 2 + ["empty (15-second poll)"] * 2)
        self.assertEqual([row["gap"] for row in self.status()["active"]], [second])
        self.assertEqual(self.status()["wait_seconds"], 15)

    def test_uncertain_queued_release_moves_to_pending_and_is_not_replayed(self):
        gap = self.acquire(1)
        start = self.now
        self.cmd("queue-release", gap, "missing_lemma")
        log = self.run_schedule(
            arm=False, jumps=[start + 5, start + 61],
            requests=[(start, "release", {"lease": str(UUID(int=1)), "reason": "missing_lemma"},
                       TimeoutError())],
        )
        self.assertIn("uncertain", log)
        state = self.status()
        self.assertEqual(state["queued_releases"], [])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        pending, = state["pending"]
        self.assertEqual((pending["action"], pending["gap"]), ("release", gap))
        self.cmd("release", gap, "missing_lemma", code=2)
        self.cmd("queue-release", gap, "missing_lemma", code=2)

    def test_release_decision_and_dispatch_commit_during_inflight_beat(self):
        first, second = [self.acquire(n) for n in (1, 2)]
        self.advance()

        def local(*args):
            result = subprocess.run(
                [sys.executable, "-c",
                 "import sys; from pathlib import Path; from desk import main; "
                 "raise SystemExit(main(sys.argv[3:], work=Path(sys.argv[1]), "
                 "clock=lambda: float(sys.argv[2]), transport=lambda *_: sys.exit(99)))",
                 str(self.work), str(self.now), *args],
                capture_output=True, text=True, timeout=5, check=True,
            )
            return result.stdout.strip()

        def renew():
            self.assertEqual(local("queue-release", first, "missing_lemma"), f"queued release {first}")
            self.assertEqual(local("dispatched", second), f"dispatched {second}")
            self.cmd("release", second, "other", code=2)  # The shared transport lock still applies.
            state = self.status()
            self.assertEqual([(r["gap"], r["action"]) for r in state["pending"]], [(first, "beat")])
            self.assertEqual(state["queued_releases"], [{"gap": first, "reason": "missing_lemma"}])
            self.assertEqual(state["undispatched"], [first])
            return reply({"lease": receipt(1)["lease"]})

        self.cmd("beat", first, response=renew)
        self.cmd("release", first, "missing_lemma", response=reply({"released": first, "reason": "missing_lemma"}))
        self.assertEqual([r["gap"] for r in self.status()["active"]], [second])

    def test_queued_release_fences_only_same_lease_uncertain_beat(self):
        first, second = [self.acquire(n) for n in (1, 2)]
        self.advance()
        start = self.now
        self.cmd("beat", first, response=TimeoutError(), code=2)
        self.cmd("queue-release", first, "missing_lemma")
        self.cmd("queue-release", second, "other")
        self.run_schedule(
            arm=False, jumps=[start + 5, start + 61],
            requests=[(start, "release", {"lease": str(UUID(int=2)), "reason": "other"},
                       reply({"released": second, "reason": "other"}))],
        )
        state = self.status()
        self.assertEqual(state["queued_releases"], [{"gap": first, "reason": "missing_lemma"}])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("release", first, "missing_lemma", code=2)
        self.assertEqual([action for action, _ in self.calls], ["next", "next", "beat", "release"])

    def test_queued_release_at_capacity_refills_without_operator_rearm(self):
        for n in range(1, 6):
            self.acquire(n)
        start = self.now
        gap = "L-meta-5"
        self.cmd("queue-release", gap, "missing_lemma")
        self.assert_timing(start + 5, start + 15)
        self.cmd("arm")
        self.assertEqual(self.status()["intake"], {
            "blocker": "release_queued", "reconsider_at": None, "gap": gap,
        })
        self.run_schedule(
            ordinary_only=False, jumps=[start + 5, start + 14, start + 15],
            requests=[
                (start, "release", {"lease": str(UUID(int=5)), "reason": "missing_lemma"},
                 reply({"released": gap, "reason": "missing_lemma"})),
                (start + 15, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(6))),
            ],
        )
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["queued_releases"], [])
        self.assertNotIn(gap, [row["gap"] for row in state["active"]])

    def test_schedule_keeps_cadence_after_http_throttle(self):
        start = self.now
        params = {"handle": desk.HANDLE}
        empty = reply({"gap": None, "retry_after_s": "600"}, retry=" ")
        log = self.run_schedule(
            jumps=[start + n for n in (14, 15, 29, 30)],
            requests=[
                (start, "next", params, reply(status=429, retry="900")),
                (start + 15, "next", params, empty),
                (start + 30, "next", params, empty),
            ],
        )
        self.assertIn("rate_limited", log.splitlines())
        self.assertEqual(log.splitlines().count("empty (15-second poll)"), 2)
        self.assertNotIn("intake cadence reverted", log)
        self.assert_timing(self.now + 5, self.now + 15)

    def test_schedule_waits_for_reconciliation_then_uses_observed_reply_time(self):
        start = self.now
        uncertain = start + 30
        observed = uncertain + 10
        resumed = observed + 15
        body = {"gap": None, "retry_after_s": 300}
        empty = reply(body)
        params = {"handle": desk.HANDLE}
        hard = params | {"hard": "1"}

        def checkpoints():
            yield start + 15
            yield uncertain
            item, = self.status()["pending"]
            self.assertEqual((item["action"], item["sent"]), ("next", uncertain))
            self.assert_timing(uncertain + 5, uncertain + 15)
            yield uncertain + 14
            self.assertEqual(self.status()["quarantined_intake"], [item["id"]])
            self.assertEqual(self.status()["intake"]["blocker"], "retry_floor")
            evidence = self.evidence(item, status=200, body=body, observed_at=observed, retry_after="900")
            self.assertEqual(self.cmd("recover", item["id"], "--evidence", evidence, code=1),
                             "empty (15-second poll)")
            self.assertEqual(self.status()["pending"], [])
            self.assert_timing(uncertain + 5, resumed)
            yield resumed - 1
            yield resumed

        log = self.run_schedule(
            ordinary_only=False, jumps=checkpoints(),
            requests=[
                (start, "next", params, empty),
                (start + 15, "next", hard, empty),
                (uncertain, "next", params, TimeoutError()),
                (resumed, "next", params, empty),
            ],
        )
        self.assertIn("uncertain", log)
        self.assertEqual(log.splitlines().count("empty (15-second poll)"), 3)
        self.assertNotIn("intake cadence reverted", log)
        self.assert_timing(resumed + 5, resumed + 15)

    def test_captured_backlog_reply_keeps_60_second_floor_across_recovery_and_restart(self):
        start = self.now
        params = {"handle": desk.HANDLE}
        empty = reply({"gap": None, "retry_after_s": 600}, retry="900")
        with patch("desk.finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_schedule(jumps=[], requests=[(start, "next", params, empty)])
        item, = self.status()["pending"]
        self.assertEqual(item["status"], 200)
        self.assert_timing(start + 5, start + 60)
        self.assertEqual(self.cmd("recover", item["id"], code=1), "empty (60-second poll)")
        self.assertEqual(self.status()["pending"], [])
        self.assert_timing(start + 5, start + 60)
        self.run_schedule(
            jumps=[start + 59, start + 60, start + 74, start + 75],
            requests=[
                (start + 60, "next", params, reply({"gap": None})),
                (start + 75, "next", params, reply({"gap": None, "retry_after_s": 300})),
            ],
        )
        self.assert_timing(start + 80, start + 90)

    def test_schedule_fills_five_ordinary_leases_without_dispatch_acknowledgments(self):
        start = self.now
        grants = [f"L-meta-{n}" for n in range(1, 6)]
        slots = [start + n * 15 for n in range(6)]
        params = {"handle": desk.HANDLE}
        log = self.run_schedule(
            # The final checkpoint is at the cleared floor for a sixth request.
            jumps=slots[1:],
            requests=[
                (slots[n - 1], "next", params | ({"another": "1"} if n > 1 else {}), reply(receipt(n)))
                for n in range(1, 6)
            ],
        )
        self.assertEqual([line for line in log.splitlines() if line.startswith("grant ")],
                         [f"grant {gap}" for gap in grants])
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["wait_seconds"], 0)
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["pending"], [])
        self.assertEqual([r["gap"] for r in state["active"]], grants)
        self.assertCountEqual(state["undispatched"], grants)

    def test_schedule_polls_without_reserve_then_prioritizes_due_beats(self):
        first, second = self.two_live_leases()
        start = first + 260  # The former two-lease reserve would renew early here.
        self.now = start
        first_due, second_due = first + desk.BEAT_INTERVAL, second + desk.BEAT_INTERVAL
        grant_at = second_due + desk.SPACING
        params = {"handle": desk.HANDLE, "another": "1"}
        self.cmd("arm")  # A previous arm must not survive scheduler startup.

        def concurrent_next():
            self.assertEqual(self.status()["wait_seconds"], 0)
            self.cmd("next", code=2)
            self.cmd("next", "--hard", code=2)

        log = self.run_schedule(
            before_arm=concurrent_next,
            jumps=[start + 15, start + 30, first_due,
                   second_due - 1, second_due, grant_at - 1, grant_at],
            requests=[
                (start, "next", params, reply({"gap": None}, retry="40")),
                (start + 15, "next", params, reply(status=429, retry="40")),
                (start + 30, "next", params, reply(receipt(1), retry="900")),
                (first_due, "beat", {"lease": str(UUID(int=1))}, reply({"lease": receipt(1)["lease"]})),
                (second_due, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
                (grant_at, "next", params, reply(receipt(3))),
            ],
        )
        self.assertIn("renewed L-meta-1 until ", log)
        self.assertIn("renewed L-meta-2 until ", log)
        self.assertEqual(log.splitlines().count("grant L-meta-3"), 1)
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["pending"], [])
        self.assertEqual([(r["gap"], r["beat"]) for r in state["active"]],
                         [("L-meta-1", first_due), ("L-meta-2", second_due), ("L-meta-3", None)])

    def test_status_distinguishes_next_floor_and_due_renewal_without_anticipation(self):
        first, _ = self.two_live_leases()
        self.assertEqual(self.status()["intake"]["blocker"], "disarmed")
        self.cmd("arm")
        self.now = first + 260
        self.assertIsNone(self.status()["intake"]["blocker"])
        self.authorize(not_before=self.now + 5)
        self.assertEqual(self.status()["intake"], {
            "blocker": "retry_floor", "reconsider_at": self.now + 5, "gap": None,
        })
        self.advance()
        state = self.status()
        self.assertEqual(state["wait_seconds"], 0)
        self.assertIsNone(state["intake"]["blocker"])
        self.now = first + desk.BEAT_INTERVAL - 1
        self.assertIsNone(self.status()["intake"]["blocker"])
        self.now += 1
        self.assertEqual(self.status()["intake"], {
            "blocker": "renewal_due", "reconsider_at": None, "gap": "L-meta-1",
        })

    def test_status_distinguishes_latest_desk_outcome_from_the_current_intake_gate(self):
        self.assertIsNone(self.status()["last_intake"])
        self.cmd("arm")
        cases = (
            (reply({"gap": None, "retry_after_s": 300}), 1, "no_offer", None, 200, "retry_floor"),
            (reply({"gap": None, "retry_after_s": 600, "checker": {"queued": 500}}),
             1, "checker_pressure", None, 200, "retry_floor"),
            (reply(receipt(1)), 0, "grant", "L-meta-1", 200, "retry_floor"),
            (desk.Reply(500, None, b"error code: 1101\n"), 2, "unresolved", None, 500, "pending_request"),
        )
        for response, code, outcome, gap, http, blocker in cases:
            with self.subTest(outcome=outcome):
                self.advance()
                self.cmd("next", response=response, code=code)
                state = self.status()
                self.assertEqual(state["intake"]["blocker"], blocker)
                self.assertEqual(state["last_intake"], {
                    "outcome": outcome, "gap": gap, "http_status": http, "sent_at": self.now,
                })
        self.assertEqual(self.status()["undispatched"], ["L-meta-1"])

    def test_schedule_renews_30_seconds_before_expiry_if_normal_beat_would_expire(self):
        expiry = self.now + 15 + desk.BEAT_INTERVAL
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        self.cmd("next", response=reply(data))
        self.advance()
        self.cmd("beat", "L-meta-1", response=reply({"lease": data["lease"]}))
        # The confirmed beat leaves the normal due time exactly at expiry.
        self.now = expiry - 31
        self.run_schedule(
            arm=False, jumps=[expiry - 30, expiry - 1],
            requests=[(expiry - 30, "beat", {"lease": str(UUID(int=1))},
                       reply({"lease": receipt(1)["lease"]}))],
        )
        self.assertEqual(self.status()["active"][0]["beat"], expiry - 30)

    def test_schedule_reports_risk_then_expiry_without_repeating_or_sending(self):
        expiry = self.now + 1200
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        self.cmd("next", response=reply(data))
        self.authorize(not_before=expiry + 60)
        log = self.run_schedule(jumps=[expiry - 1, expiry, expiry + 1, expiry + 61], requests=[])
        lines = log.splitlines()
        risk = [i for i, line in enumerate(lines) if line.startswith("renewal at risk L-meta-1;")]
        expired = [i for i, line in enumerate(lines) if line.startswith("lease expired L-meta-1;")]
        self.assertEqual((len(risk), len(expired)), (1, 1))
        self.assertLess(risk[0], expired[0])
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE})])
        self.assertEqual(self.status()["intake"], {
            "blocker": "expired_lease", "reconsider_at": None, "gap": "L-meta-1",
        })

    def test_schedule_reserves_one_ambiguous_slot_but_releases_renews_and_dispatches_other_grants(self):
        first, second = self.two_live_leases()
        third = self.acquire(3)
        self.advance()
        start = self.now

        def checkpoints():
            self.cmd("queue-release", third, "other")
            yield start + 1
            yield from (first + 260, first + 275, first + 600, second + 600, first + 800)

        log = self.run_schedule(
            jumps=checkpoints(),
            requests=[
                (start, "next", {"handle": desk.HANDLE, "another": "1"}, TimeoutError("private-value")),
                (start + 1, "release", {"lease": str(UUID(int=3)), "reason": "other"},
                 reply({"released": third, "reason": "other"})),
                (first + 260, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(4))),
                (first + 275, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(5))),
                (first + 600, "beat", {"lease": str(UUID(int=1))}, reply({"lease": receipt(1)["lease"]})),
                (second + 600, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
            ],
        )
        self.assertIn("uncertain", log)
        self.assertIn(f"release released {third}", log)
        self.assertNotIn("private-value", log)
        state = self.status()
        item, = state["pending"]
        self.assertEqual((item["action"], item["gap"], item["sent"]), ("next", None, start))
        self.assertEqual(state["quarantined_intake"], [item["id"]])
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual([r["beat"] for r in state["active"]], [first + 600, second + 600, None, None])
        self.assertIn("L-meta-4", state["undispatched"])
        self.assertIn("L-meta-5", state["undispatched"])
        with self.assertRaisesRegex(desk.DeskError, "blocked by a quarantined ordinary request"):
            desk.queue_named(self.work, "L-meta-6", self.named_review(), self.now)
        self.assertEqual(desk.named_history(self.work), [])

    def independent_next_fixture(self, count=1):
        for n in range(1, count + 1):
            self.acquire(n)
        self.cmd("arm")
        self.advance()
        self.cmd("next", response=TimeoutError(), code=2)
        original, = self.status()["pending"]
        self.now += desk.REQUEST_TIMEOUT
        self.cmd("quarantine-next", original["id"])
        self.cmd("release", "L-meta-1", "other",
                 response=desk.Reply(500, None, b"error code: 1101\n"), code=2)
        missing = [r for r in self.status()["pending"] if r["action"] == "release"]
        self.advance()
        return original["id"], missing[0]["id"]

    @patch.object(desk.upstream, "refresh", lambda _: desk.upstream.Accepted("a" * 40, False))
    def test_independent_next_records_new_grant_without_resolving_old_requests(self):
        original, release = self.independent_next_fixture(3)
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE lease SET expiry=? WHERE gap='L-meta-1'", (self.now - 1,))
        self.assertIsNone(self.status()["intake"]["blocker"])
        self.assertEqual(self.cmd("next-independent", release, response=reply(receipt(4))), "grant L-meta-4")
        state = self.status()
        self.assertEqual({r["id"] for r in state["pending"]}, {original, release})
        self.assertEqual(state["quarantined_intake"], [original])
        self.assertEqual([r["gap"] for r in state["active"]], [f"L-meta-{n}" for n in range(1, 5)])
        self.assertEqual(self.calls[-1], ("next", {"handle": desk.HANDLE, "another": "1"}))
        self.advance()
        self.cmd("next-independent", release, code=2)

    @patch.object(desk.upstream, "refresh", lambda _: desk.upstream.Accepted("a" * 40, False))
    def test_independent_next_preserves_an_aliased_reply_for_recovery(self):
        original, release = self.independent_next_fixture()
        alias = receipt(2) | {"gap": receipt(1)["gap"]}
        self.cmd("next-independent", release, response=reply(alias), code=2)
        state = self.status()
        extra, = [r for r in state["pending"] if r["id"] not in (original, release)]
        self.assertEqual((extra["action"], extra["status"]), ("next", 200))
        self.assertEqual([r["gap"] for r in state["active"]], ["L-meta-1"])

    @patch.object(desk.upstream, "refresh", lambda _: desk.upstream.Accepted("a" * 40, False))
    def test_independent_next_blocks_at_conservative_capacity_and_does_not_retry_saturation(self):
        for count in (4, 1):
            with self.subTest(known=count), tempfile.TemporaryDirectory(dir=self.work) as path:
                old_work, old_now = self.work, self.now
                try:
                    self.work = Path(path)
                    self.authorize()
                    _, release = self.independent_next_fixture(count)
                    calls = len(self.calls)
                    if count == 1:
                        self.cmd("next-independent", release, response=reply({
                            "gap": None, "note": "too many grants"
                        }), code=1)
                        calls += 1
                        self.advance()
                    self.cmd("next-independent", release, code=2)
                    self.assertEqual(len(self.calls), calls)
                finally:
                    self.work, self.now = old_work, old_now

    def test_schedule_allows_one_ordinary_next_for_an_ended_release_and_quarantine(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        old = []

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield start + 1
            old.extend(self.status()["pending"])
            yield start + 14
            yield start + 15
            yield start + 30

        self.run_schedule(ordinary_only=False, jumps=checkpoints(), requests=[
            (start, "next", params, TimeoutError()),
            (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"},
             desk.Reply(500, None, b"error code: 1101\n")),
            (start + 15, "next", params, reply(receipt(2))),
        ])
        state = self.status()
        self.assertEqual(state["pending"], old)
        self.assertEqual(state["undispatched"], [gap, "L-meta-2"])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("dispatched", "L-meta-2")
        self.run_schedule(ordinary_only=False, arm=False, jumps=[start + 45], requests=[])
        self.cmd("arm", code=2)
        self.assertEqual(self.status()["pending"], old)
        self.assertEqual(self.status()["undispatched"], [gap])

    def test_automatic_independent_next_replans_when_renewal_becomes_due_before_send(self):
        gap, renewal = self.acquire(1), self.acquire(2)
        self.advance()
        start = self.now
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE lease SET expiry=?,beat=? WHERE gap=?",
                       (start + 16 + desk.REQUEST_TIMEOUT, start, renewal))
        params = {"handle": desk.HANDLE, "another": "1"}
        original_dispatch = desk.dispatch

        def dispatch(db, args, *rest, **kwargs):
            if getattr(args, "independent_release", None) and self.now == start + 15:
                self.now += 1
            return original_dispatch(db, args, *rest, **kwargs)

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield from (start + 1, start + 15, start + 21, start + 36)

        with patch.object(desk, "dispatch", dispatch):
            self.run_schedule(jumps=checkpoints(), requests=[
                (start, "next", params, TimeoutError()),
                (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"},
                 desk.Reply(500, None, b"error code: 1101\n")),
                (start + 16, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
                (start + 21, "next", params, reply(receipt(3))),
            ])
        self.assertIn("L-meta-3", self.status()["undispatched"])

    def test_automatic_independent_next_does_not_repeat_or_promote_ambiguous_grants(self):
        for release_reply, intake_reply, extra in (
            (desk.Reply(500, None, b"other failure"), None, ()),
            (TimeoutError(), None, ()),
            (desk.Reply(500, None, b"error code: 1101\n"), TimeoutError(), (None,)),
            (desk.Reply(500, None, b"error code: 1101\n"),
             reply(receipt(2) | {"gap": receipt(1)["gap"]}), (200,)),
            (desk.Reply(500, None, b"error code: 1101\n"),
             reply(receipt(2) | {"lease": receipt(1)["lease"]}), (200,)),
        ):
            with self.subTest(release=type(release_reply).__name__, next=type(intake_reply).__name__), \
                    tempfile.TemporaryDirectory(dir=self.work) as path:
                old_work, old_now = self.work, self.now
                try:
                    self.work = Path(path)
                    self.authorize()
                    gap = self.acquire(1)
                    self.advance()
                    start = self.now
                    params = {"handle": desk.HANDLE, "another": "1"}
                    old = []

                    def checkpoints():
                        self.cmd("queue-release", gap, "other")
                        yield start + 1
                        old.extend(self.status()["pending"])
                        yield start + 15
                        yield start + 30

                    expected = [
                        (start, "next", params, TimeoutError()),
                        (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"}, release_reply),
                    ]
                    if intake_reply is not None:
                        expected.append((start + 15, "next", params, intake_reply))
                    self.run_schedule(jumps=checkpoints(), requests=expected)
                    state = self.status()
                    self.assertEqual(state["pending"][:2], old)
                    self.assertEqual(tuple(r["status"] for r in state["pending"][2:]), extra)
                    self.assertEqual(state["quarantined_intake"], [old[0]["id"]])
                    self.assertEqual(state["undispatched"], [gap])
                    self.assertEqual(state["intake"]["blocker"], "pending_request")
                finally:
                    self.work, self.now = old_work, old_now

    def test_automatic_independent_next_does_not_send_when_stop_latches_after_planning(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        original_dispatch = desk.dispatch

        def dispatch(db, args, *rest, **kwargs):
            if getattr(args, "independent_release", None):
                with desk._local_writer(self.work) as local:
                    desk._latch_stop(local, "a" * 40)
            return original_dispatch(db, args, *rest, **kwargs)

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield from (start + 1, start + 15, start + 30)

        with patch.object(desk, "dispatch", dispatch):
            self.run_schedule(jumps=checkpoints(), requests=[
                (start, "next", params, TimeoutError()),
                (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"},
                 desk.Reply(500, None, b"error code: 1101\n")),
            ])
        self.assertEqual(self.status()["intake"]["blocker"], "upstream_stop")
        with desk.writer(self.work) as db:
            self.assertFalse(db.execute("SELECT 1 FROM independent_next").fetchone())

    def test_second_unanswered_next_fences_intake_and_manual_next_cannot_bypass_quarantine(self):
        start = self.now
        params = {"handle": desk.HANDLE}
        self.run_schedule(
            ordinary_only=False, jumps=[start + 15, start + 30, start + 45],
            requests=[
                (start, "next", params, TimeoutError()),
                (start + 15, "next", params | {"another": "1"}, TimeoutError()),
            ],
        )
        state = self.status()
        original, second = state["pending"]
        self.assertEqual(state["quarantined_intake"], [original["id"]])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("next", code=2)
        self.now += desk.REQUEST_TIMEOUT
        self.cmd("quarantine-next", second["id"], code=2)
        self.assertEqual(len(self.calls), 2)

    def test_schedule_fences_only_the_ambiguous_beat_and_intake(self):
        first, second = self.two_live_leases()
        sent = second + desk.BEAT_INTERVAL - 3
        self.now = sent
        floor = sent + desk.SPACING
        self.run_schedule(
            arm=False, jumps=[second + desk.BEAT_INTERVAL, floor - 1, floor, floor + 100],
            requests=[
                (sent, "beat", {"lease": str(UUID(int=1))}, TimeoutError()),
                (floor, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
            ],
        )
        state = self.status()
        item, = state["pending"]
        self.assertEqual((item["action"], item["gap"], item["sent"]), ("beat", "L-meta-1", sent))
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.assertEqual([r["beat"] for r in state["active"]], [first, floor])

    def test_schedule_does_not_request_at_capacity_but_fills_a_confirmed_loss(self):
        expiry = self.now + 1000
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        self.cmd("next", response=reply(data))
        for n in range(2, 6):
            self.acquire(n)
        self.advance()
        due = expiry - 600
        log = self.run_schedule(
            jumps=[self.now + 1, due - 1, due, due + 4, due + 5, due + 20],
            requests=[
                (due, "beat", {"lease": str(UUID(int=1))}, reply(status=410, retry="73")),
                (due + 5, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(6))),
            ],
        )
        self.assertIn("gone L-meta-1", log)
        self.assertIn("grant L-meta-6", log)
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual([r["gap"] for r in state["active"]], [f"L-meta-{n}" for n in range(2, 7)])

    def test_schedule_rechecks_authority_after_sleep(self):
        gap = self.acquire(1)

        def park(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 2)
            self.cmd("queue-release", gap, "other")
            (self.work / "authority.json").unlink()

        self.cmd("schedule", sleep=park, code=2)
        self.cmd("release", gap, "other", code=2)
        self.assertEqual(self.status()["queued_releases"], [{"gap": gap, "reason": "other"}])
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE})])

    def test_next_preserves_expired_grant_without_retrying(self):
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(self.now - 1, timezone.utc).isoformat()
        self.assertEqual(self.cmd("next", response=reply(data), code=1), "grant L-meta-1")
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE})])
        state = self.status()
        self.assertEqual([r["gap"] for r in state["active"]], ["L-meta-1"])
        self.assertEqual(state["undispatched"], ["L-meta-1"])
        self.cmd("dispatched", "L-meta-1", code=2)
        self.assertEqual(self.status()["undispatched"], ["L-meta-1"])

    def test_final_beat_release_and_reissue(self):
        g = self.acquire(1)
        self.advance()
        expired = datetime.fromtimestamp(self.now - 1, timezone.utc).isoformat()
        self.cmd("beat", g, response=reply({"lease": receipt(1)["lease"] | {"expires_at": expired}}), code=1)
        self.advance()
        self.cmd("beat", g, response=reply({"lease": receipt(1)["lease"]}))
        row, = self.status()["active"]
        self.assertEqual(row["beat"], self.now)
        self.advance()
        self.cmd("release", g, "exhausted", code=2)
        self.cmd("release", g, "other", "--program", "a" * 64, code=2)
        self.cmd("release", g, "exhausted", "--program", "a" * 64,
                 response=reply({"released": g, "reason": "exhausted"}))
        self.assertEqual(self.calls[-1], ("release", {"lease": str(UUID(int=1)), "reason": "exhausted", "program": "a" * 64}))
        self.cmd("receipt", g, code=2)
        self.assertFalse(self.status()["active"])
        self.advance()
        self.cmd("next", response=reply(receipt(1)), code=2)

    def test_gone_retires_only_addressed_lease(self):
        first, second, third = [self.acquire(n) for n in range(1, 4)]
        self.advance()
        self.cmd("beat", first, response=reply(status=410), code=1)
        self.advance()
        self.cmd("release", second, "other", response=reply(status=410), code=1)
        self.assertEqual([r["gap"] for r in self.status()["active"]], [third])
        self.advance()
        self.cmd("next", response=reply(status=410), code=2)
        self.assertEqual(len(self.status()["pending"]), 1)
        self.assertEqual([r["gap"] for r in self.status()["active"]], [third])

    def test_concurrent_status_and_restart_after_original_reply(self):
        start = self.now
        self.cmd("arm")

        def received():
            item, = self.status()["pending"]
            self.assertEqual(item["action"], "next")
            self.cmd("next", code=2)  # lock is held across transport
            self.now += 7
            return reply(receipt(3), retry="250")

        with patch("desk.finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cmd("next", response=received)
        item, = self.status()["pending"]
        self.assert_timing(start + 12, start + 22)
        self.cmd("next", code=2)
        self.cmd("recover", item["id"])
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assert_timing(start + 12, start + 22)
        self.assertEqual(state["undispatched"], ["L-meta-3"])
        self.assertEqual(json.loads(Path(self.cmd("receipt", "L-meta-3")).read_bytes()), receipt(3))
        self.cmd("recover", item["id"], code=2)
        self.assertEqual(len(self.calls), 1)

    def test_lost_reply_external_evidence_and_independent_renewal(self):
        g = self.acquire(1)
        self.advance()
        sent = self.now

        def lost_reply():
            self.now += 30
            raise TimeoutError("private-value")

        self.cmd("next", response=lost_reply, code=2)
        self.assert_timing(sent + 5, sent + 15)
        item, = self.status()["pending"]
        self.cmd("recover", item["id"], code=2)
        self.cmd("next", code=2)
        self.cmd("beat", g, response=reply({"lease": receipt(1)["lease"]}))
        for mismatch in ({"request": "wrong"}, {"action": "beat"}, {"handle": "other"}, {"gap": g},
                         {"source": ""}, {"observed_at": 1}, {"outcome": "guess"}):
            evidence = self.evidence(item, status=200, body=receipt(2), **mismatch)
            self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        evidence = self.evidence(item, status=200, body=receipt(2), retry_after="500")
        self.cmd("recover", item["id"], "--evidence", evidence)
        self.assert_timing(self.now + 5, self.now + 15)
        self.assertEqual(json.loads(Path(self.cmd("receipt", "L-meta-2")).read_bytes()), receipt(2))
        self.assertEqual(len(self.calls), 3)

    def test_corrected_grant_cannot_replace_captured_identity(self):
        damaged = receipt(2)
        damaged["gap"]["file"] = receipt(3)["gap"]["file"]
        self.cmd("next", response=reply(damaged), code=2)
        item, = self.status()["pending"]
        for body in (receipt(3), receipt(2) | {"lease": receipt(3)["lease"]}):
            evidence = self.evidence(item, status=200, body=body)
            self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        evidence = self.evidence(item, status=200, body=receipt(2))
        self.cmd("recover", item["id"], "--evidence", evidence)
        self.assertEqual(json.loads(Path(self.cmd("receipt", "L-meta-2")).read_bytes()), receipt(2))

    def test_server_failure_stays_pending_without_honoring_recovery_headers(self):
        gap = self.acquire(1)
        self.advance()
        sent = self.now

        def failure():
            self.now += 3
            return reply({"error": "private"}, status=503, retry="500")

        self.cmd("next", response=failure, code=2)
        item, = self.status()["pending"]
        self.assert_timing(sent + 8, sent + 18)
        evidence = self.evidence(item, status=503, body={}, retry_after="900")
        self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        self.assertEqual(self.status()["pending"], [item])
        self.assert_timing(sent + 8, sent + 18)
        self.cmd("beat", gap, code=2)
        self.now = sent + 8
        self.cmd("beat", gap, response=reply({"lease": receipt(1)["lease"]}))
        (self.work / "authority.json").unlink()
        self.cmd("beat", gap, code=2)
        self.cmd("release", gap, "other", code=2)
        self.assertEqual(self.status()["active"][0]["gap"], gap)
        self.assertEqual([action for action, _ in self.calls], ["next", "next", "beat"])

    def test_worker_error_requires_complete_newer_board_before_intake_can_resume(self):
        self.cmd("next", response=desk.Reply(500, None, b"error code: 1101\n"), code=2)
        item, = self.status()["pending"]
        stamp = lambda offset: datetime.fromtimestamp(self.now + offset, timezone.utc).isoformat()
        row = {"id": "L-meta-5", "held": 1, "holders": [{"handle": "someone-else"}]}
        board = {"updated_at": stamp(1), "open_gaps": 1, "held_now": 1, "gaps": [row]}
        for incomplete in (
            board | {"updated_at": stamp(0)},
            board | {"updated_at": stamp(60)},
            board | {"open_gaps": 2},
            board | {"held_now": 2},
            board | {"open_gaps": 2, "held_now": 2, "gaps": [row, row]},
            board | {"gaps": [row | {"holders": []}]},
            board | {"gaps": [row | {"holders": [{}]}]},
            board | {"gaps": [row | {"holders": [{"handle": desk.HANDLE.upper()}]}]},
        ):
            with self.subTest(board=incomplete):
                self.advance()
                self.cmd("recover", item["id"], "--board", str(self.file("board.json", incomplete)), code=2)
                self.assertEqual(self.status()["pending"], [item])
                self.cmd("next", code=2)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.cmd("recover", item["id"], "--board", str(self.file("board.json", board))),
            "reconciled: empty_holding",
        )
        self.assertEqual(self.status()["pending"], [])
        self.assertEqual(self.status()["active"], [])
        self.acquire(2)
        self.assertEqual([r["gap"] for r in self.status()["active"]], ["L-meta-2"])

    def test_expired_release_and_quarantine_require_fresh_zero_holding_board(self):
        quarantine, release = self.independent_next_fixture()
        expiry = self.now
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE lease SET expiry=? WHERE gap='L-meta-1'", (expiry,))
        self.now += 120
        board = {"updated_at": datetime.fromtimestamp(expiry + 1, timezone.utc).isoformat(),
                 "open_gaps": 0, "held_now": 0, "gaps": []}
        headers = self.work / "headers.txt"
        headers.touch(mode=0o600)
        command = ("recover-empty-board", quarantine, release, "--board", str(self.work / "board.json"),
                   "--headers", str(headers))
        our_row = {"id": "L-meta-1", "held": 1, "holders": [{"handle": desk.HANDLE}]}
        now = self.now
        for date, cache, body in (
            (expiry, "no-store", board),
            (expiry + 2, "no-store", board),
            (now, "public, max-age=15", board),
            (now, "no-store", board | {"held_now": 1, "open_gaps": 1, "gaps": [our_row]}),
        ):
            with self.subTest(date=date, cache=cache, held=body["held_now"]):
                headers.write_text(f"HTTP/2 200\nDate: {formatdate(date, usegmt=True)}\nCache-Control: {cache}\n")
                self.file("board.json", body)
                self.cmd(*command, code=2)
                self.assertEqual({r["id"] for r in self.status()["pending"]}, {quarantine, release})
                self.assertEqual(self.status()["active"][0]["gap"], "L-meta-1")
        headers.write_text(f"HTTP/2 200\nDate: {formatdate(now, usegmt=True)}\nCache-Control: no-store\n")
        self.file("board.json", board)
        calls = len(self.calls)
        self.assertEqual(self.cmd(*command), "reconciled both requests: empty_holding")
        self.assertEqual(len(self.calls), calls)
        state = self.status()
        self.assertEqual((state["pending"], state.get("quarantined_intake"), state["active"]), ([], None, []))
        self.assertIsNone(state["intake"]["blocker"])
        self.acquire(2)
        self.assertEqual([r["gap"] for r in self.status()["active"]], ["L-meta-2"])

    def test_board_does_not_override_a_timeout_or_a_recorded_lease(self):
        for response in (TimeoutError(), desk.Reply(500, None, b"error code: 1101\n")):
            with self.subTest(response=response):
                if isinstance(response, desk.Reply):
                    self.acquire(1)
                self.advance()
                self.cmd("next", response=response, code=2)
                item, = self.status()["pending"]
                self.now += 1
                board = {"updated_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                         "open_gaps": 0, "held_now": 0, "gaps": []}
                self.cmd("recover", item["id"], "--board", str(self.file("board.json", board)), code=2)
                self.assertEqual(self.status()["pending"], [item])
                if isinstance(response, TimeoutError):
                    self.cmd("recover", item["id"], "--evidence", self.evidence(item, outcome="not_applied"))

    def test_mismatched_beat_and_release_never_authorize_submission(self):
        g = self.acquire(1)
        self.advance()
        self.cmd("beat", g, response=reply({"lease": receipt(2)["lease"]}), code=2)
        item, = self.status()["pending"]
        self.advance()
        self.cmd("release", g, "other", code=2)
        self.assertIsNone(self.status()["active"][0]["beat"])
        token = receipt(1)["lease"]["id"]
        evidence = self.evidence(item, lease=token, outcome="not_applied")
        self.cmd("recover", item["id"], "--evidence", evidence)
        self.cmd("release", g, "other", response=reply({"released": g, "reason": "submitted"}), code=2)
        item, = self.status()["pending"]
        evidence = self.evidence(item, outcome="inactive", lease=token, affected_lease=str(UUID(int=2)), affected_gap=g)
        self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        evidence = self.evidence(item, outcome="inactive", lease=token, affected_lease=token, affected_gap=g)
        self.cmd("recover", item["id"], "--evidence", evidence)
        self.assertEqual(self.status()["active"], [])


if __name__ == "__main__":
    unittest.main()
