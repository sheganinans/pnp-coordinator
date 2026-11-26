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
            return response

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

    def evidence(self, item, **fields):
        data = {"request": item["id"], "action": item["action"], "gap": item["gap"],
                "lease": None, "handle": desk.HANDLE, "observed_at": self.now,
                "outcome": "reply", "source": "private correlated desk confirmation"}
        return str(self.file("confirmation.json", data | fields))

    def test_stop_uses_only_accepted_root_and_preserves_queued_release(self):
        gap = self.acquire(1)
        self.advance()
        base = self.work / "proofs"
        base.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", base, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                stderr=subprocess.DEVNULL, text=True).strip()

        git("init", "-q", "--object-format=sha1", "--template=")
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
            yield uncertain + 20  # The send-time floor has passed, but the pending row still fences intake.
            self.assertEqual(self.status()["intake"]["blocker"], "pending_request")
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

    def test_schedule_never_replays_ambiguous_next_but_releases_and_renews(self):
        first, second = self.two_live_leases()
        third = self.acquire(3)
        self.advance()
        start = self.now

        def checkpoints():
            self.cmd("queue-release", third, "other")
            yield start + 1
            yield from (first + 260, first + 600, second + 600, first + 800)

        log = self.run_schedule(
            jumps=checkpoints(),
            requests=[
                (start, "next", {"handle": desk.HANDLE, "another": "1"}, TimeoutError("private-value")),
                (start + 1, "release", {"lease": str(UUID(int=3)), "reason": "other"},
                 reply({"released": third, "reason": "other"})),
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
        self.assertEqual([r["beat"] for r in state["active"]], [first + 600, second + 600])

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
