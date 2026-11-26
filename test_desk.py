"""Offline command-flow tests. Every invocation injects a transport and a clock."""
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

    def acquire(self, n, *options):
        self.advance()
        self.cmd("next", *options, response=reply(receipt(n)))
        return f"L-meta-{n}"

    def two_live_leases(self):
        beats = []
        for n in (1, 2):
            self.acquire(n)
        for n in (1, 2):
            self.advance()
            self.cmd("beat", f"L-meta-{n}", response=reply({"lease": receipt(n)["lease"]}))
            beats.append(self.now)
        self.advance()
        return beats

    def run_schedule(self, *, jumps, requests, before_arm=None, ordinary_only=True):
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
            self.assertFalse(starting, "request before first sleep")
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
        self.assertEqual(self.status()["wait_seconds"], 9)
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
        self.assertEqual(state["wait_seconds"], 601)
        self.cmd("next", code=2)

    def test_shared_floor_on_grants_429_and_no_grant(self):
        self.cmd("next", response=reply(receipt(1), retry="241"))
        self.assertEqual(self.status()["wait_seconds"], 241)
        self.cmd("beat", "L-meta-1", code=2)
        self.advance()
        self.cmd("beat", "L-meta-1", response=reply(status=429, retry=formatdate(self.now + 480, usegmt=True)), code=1)
        self.assertEqual(self.status()["wait_seconds"], 480)
        self.cmd("release", "L-meta-1", "other", code=2)
        self.assertFalse(self.status()["pending"])
        self.advance()
        self.cmd("next", response=reply({"gap": None}, retry="bogus"), code=1)
        self.assertEqual(self.status()["wait_seconds"], desk.BACKOFF)
        self.advance()
        self.cmd("next", response=reply(status=429), code=1)
        self.assertEqual(self.status()["wait_seconds"], desk.BACKOFF)

    def test_manual_next_keeps_standard_empty_reply_floor(self):
        empty = reply({"gap": None, "retry_after_s": 300})
        for options in ((), ("--hard",)):
            with self.subTest(options=options):
                self.advance()
                self.assertEqual(self.cmd("next", *options, response=empty, code=1), "empty")
                self.assertEqual(self.status()["wait_seconds"], 300)
                self.now += 299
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
            ["empty (15-second retry)"] * len(slots),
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
        self.assertEqual(log.splitlines().count("empty (15-second retry)"), 3)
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
            yield start + 10

        ordinary = {"handle": desk.HANDLE, "another": "1"}
        self.run_schedule(
            ordinary_only=False, jumps=checkpoints(),
            requests=[(start, "next", ordinary, reply(receipt(5))),
                      (start + 10, "next", ordinary, reply(receipt(6)))],
        )

    def test_queued_release_renews_other_due_lease_then_releases_before_intake(self):
        first_beat, second_beat = self.two_live_leases()
        first, second = "L-meta-1", "L-meta-2"
        start = second_beat + desk.BEAT_INTERVAL
        self.now = first_beat + desk.BEAT_INTERVAL - 1
        # Queue while disarmed; this is a local decision, not a request.
        self.cmd("queue-release", first, "exhausted", "--program", "A" * 64)
        self.cmd("queue-release", first, "exhausted", "--program", "a" * 64)
        self.cmd("queue-release", first, "other", code=2)
        self.assertEqual(self.status()["queued_releases"], [{"gap": first, "reason": "exhausted"}])
        self.assertEqual(self.status()["active"][0]["beat"], first_beat)
        log = self.run_schedule(
            # Both leases become due once the operator arms the scheduler.
            before_arm=lambda: setattr(self, "now", start),
            jumps=[start + n for n in (4, 5, 9, 10)],
            requests=[
                (start, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
                (start + 5, "release", {"lease": str(UUID(int=1)), "reason": "exhausted", "program": "a" * 64},
                 reply({"released": first, "reason": "exhausted"})),
                (start + 10, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(3))),
            ],
        )
        self.assertIn(f"release released {first}", log)
        self.assertEqual(self.status()["queued_releases"], [])
        self.assertEqual([row["gap"] for row in self.status()["active"]], [second, "L-meta-3"])

    def test_uncertain_queued_release_moves_to_pending_and_is_not_replayed(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        self.cmd("queue-release", gap, "missing_lemma")
        log = self.run_schedule(
            jumps=[start + desk.BACKOFF + 1],
            requests=[(start, "release", {"lease": str(UUID(int=1)), "reason": "missing_lemma"},
                       TimeoutError())],
        )
        self.assertIn("uncertain", log)
        state = self.status()
        self.assertEqual(state["queued_releases"], [])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        pending, = state["pending"]
        self.assertEqual((pending["action"], pending["gap"]), ("release", gap))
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
            state = self.status()
            self.assertEqual([(r["gap"], r["action"]) for r in state["pending"]], [(first, "beat")])
            self.assertEqual(state["queued_releases"], [{"gap": first, "reason": "missing_lemma"}])
            self.assertEqual(state["undispatched"], [first])
            return reply({"lease": receipt(1)["lease"]})

        self.cmd("beat", first, response=renew)
        self.advance()
        self.cmd("release", first, "missing_lemma", response=reply({"released": first, "reason": "missing_lemma"}))
        self.assertEqual([r["gap"] for r in self.status()["active"]], [second])

    def test_queued_release_waits_for_same_lease_uncertain_beat(self):
        gap = self.acquire(1)
        self.advance()
        self.cmd("beat", gap, response=TimeoutError(), code=2)
        self.cmd("queue-release", gap, "missing_lemma")
        self.advance()
        state = self.status()
        self.assertEqual(state["queued_releases"], [{"gap": gap, "reason": "missing_lemma"}])
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("release", gap, "missing_lemma", code=2)
        self.assertEqual([action for action, _ in self.calls], ["next", "beat"])

    def test_queued_release_at_capacity_refills_without_operator_rearm(self):
        for n in range(1, 6):
            self.acquire(n)
        start = self.now + 5
        gap = "L-meta-5"
        self.cmd("queue-release", gap, "missing_lemma")
        self.assertEqual(self.status()["wait_seconds"], 5)
        self.cmd("arm")
        self.assertEqual(self.status()["intake"], {
            "blocker": "retry_floor", "reconsider_at": start, "gap": gap,
        })
        self.run_schedule(
            ordinary_only=False, jumps=[start - 1, start, start + 5, start + 10],
            requests=[
                (start, "release", {"lease": str(UUID(int=5)), "reason": "missing_lemma"},
                 reply({"released": gap, "reason": "missing_lemma"})),
                (start + 5, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(6))),
            ],
        )
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["queued_releases"], [])
        self.assertNotIn(gap, [row["gap"] for row in state["active"]])

    def test_schedule_resumes_fast_cadence_after_honoring_nonstandard_wait(self):
        body = {"gap": None, "retry_after_s": 300}
        empty = reply(body)
        params = {"handle": desk.HANDLE}
        for kind, response, full_wait in (
            ("short HTTP Retry-After", reply(body, retry="30"), 300),
            ("blank HTTP Retry-After", reply(body, retry=""), 300),
            ("long HTTP Retry-After", reply(body, retry="450"), 450),
            ("different HTTP success", reply(body, status=201), 300),
            ("different JSON wait", reply(body | {"retry_after_s": 240}), 240),
            ("checker backlog with HTTP Retry-After",
             reply(body | {"retry_after_s": 600, "checker": {"queued": 424}}, retry="700"), 700),
            ("string instead of numeric JSON wait", reply(body | {"retry_after_s": "300"}), desk.BACKOFF),
        ):
            with self.subTest(kind=kind):
                self.advance()
                start = self.now
                exceptional = start + 15
                resumed = exceptional + full_wait
                log = self.run_schedule(
                    jumps=[exceptional - 1, exceptional, resumed - 1, resumed, resumed + 14, resumed + 15],
                    requests=[
                        (start, "next", params, empty),
                        (exceptional, "next", params, response),
                        (resumed, "next", params, empty),
                        (resumed + 15, "next", params, empty),
                    ],
                )
                self.assertEqual(log.splitlines().count("empty (15-second retry)"), 3)
                self.assertEqual(log.splitlines().count("empty"), 1)
                self.assertEqual(self.status()["wait_seconds"], 15)

    def test_paired_schedule_polls_every_minute_for_repeated_600_then_returns_to_15(self):
        start = self.now
        params = {"handle": desk.HANDLE}
        hard = params | {"hard": "1"}
        backlog = reply({"gap": None, "retry_after_s": 600, "checker": {"queued": 424}})
        no_telemetry = reply({"gap": None, "retry_after_s": 600})
        standard = reply({"gap": None, "retry_after_s": 300})
        log = self.run_schedule(
            ordinary_only=False, jumps=[start + n for n in (59, 60, 119, 120, 179, 180, 194, 195)],
            requests=[
                (start, "next", params, backlog),
                (start + 60, "next", hard, no_telemetry),
                (start + 120, "next", params, backlog),
                (start + 180, "next", hard, standard),
                (start + 195, "next", params, standard),
            ],
        )
        self.assertEqual(log.splitlines().count("empty (60-second retry)"), 3)
        self.assertEqual(log.splitlines().count("empty (15-second retry)"), 2)
        self.assertEqual(self.status()["wait_seconds"], 15)

    def test_schedule_reverts_after_http_throttle_until_restart(self):
        start = self.now
        resumed = start + desk.BACKOFF
        params = {"handle": desk.HANDLE}
        log = self.run_schedule(
            jumps=[resumed - 1, resumed],
            requests=[
                (start, "next", params, reply(status=429)),
                (resumed, "next", params, reply({"gap": None, "retry_after_s": 300})),
            ],
        )
        self.assertIn("intake cadence reverted: HTTP throttle", log.splitlines())
        self.assertNotIn("empty (15-second retry)", log.splitlines())
        self.assertEqual(self.status()["wait_seconds"], 300)

    def test_schedule_reverts_after_uncertainty_until_restart(self):
        start = self.now
        uncertain = start + 15
        resumed = uncertain + 300
        body = {"gap": None, "retry_after_s": 300}
        empty = reply(body)
        params = {"handle": desk.HANDLE}

        def checkpoints():
            yield uncertain
            state = self.status()
            item, = state["pending"]
            self.assertEqual((item["action"], item["sent"]), ("next", uncertain))
            self.assertEqual(state["wait_seconds"], desk.BACKOFF)
            yield resumed - 1
            self.assertEqual(self.status()["intake"]["blocker"], "pending_request")
            evidence = self.evidence(item, status=200, body=body, observed_at=uncertain)
            self.assertEqual(self.cmd("recover", item["id"], "--evidence", evidence, code=1), "empty")
            state = self.status()
            self.assertEqual(state["pending"], [])
            self.assertEqual(state["not_before"], resumed)
            yield resumed

        log = self.run_schedule(
            jumps=checkpoints(),
            requests=[
                (start, "next", params, empty),
                (uncertain, "next", params, TimeoutError()),
                (resumed, "next", params, empty),
            ],
        )
        self.assertIn("uncertain", log)
        self.assertEqual(log.splitlines().count("empty (15-second retry)"), 1)
        self.assertEqual(log.count("\nintake cadence reverted"), 1)
        self.assertEqual(self.status()["wait_seconds"], 300)

        # The next process starts with ordinary cadence enabled but cannot
        # shorten the previous process's persisted full floor.
        restart_at = self.now + 300
        log = self.run_schedule(
            jumps=[restart_at - 1, restart_at],
            requests=[(restart_at, "next", params, empty)],
        )
        self.assertIn("empty (15-second retry)", log.splitlines())
        self.assertNotIn("intake cadence reverted", log)
        self.assertEqual(self.status()["wait_seconds"], 15)

    def test_schedule_recovers_a_captured_empty_at_full_floor(self):
        empty = reply({"gap": None, "retry_after_s": 300})
        with patch("desk.finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_schedule(
                jumps=[],
                requests=[(self.now, "next", {"handle": desk.HANDLE}, empty)],
            )
        state = self.status()
        item, = state["pending"]
        self.assertEqual(item["status"], 200)
        self.assertEqual(state["wait_seconds"], 300)
        self.assertEqual(self.cmd("recover", item["id"], code=1), "empty")
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["wait_seconds"], 300)

    def test_schedule_fills_five_ordinary_leases_without_dispatch_acknowledgments(self):
        start = self.now
        grants = [f"L-meta-{n}" for n in range(1, 6)]
        slots = [start + n * desk.SPACING for n in range(6)]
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

    def test_schedule_renews_two_leases_early_then_registers_one_grant(self):
        first, second = self.two_live_leases()
        start = self.now
        replay_at = start + 80
        # With two leases, the reserve is 300 backoff + 30 request + 2 * 5
        # spacing. Each early beat lands exactly 340 seconds before its due time.
        first_early, second_early = first + 260, second + 260
        grant_at = second_early + desk.SPACING
        params = {"handle": desk.HANDLE, "another": "1"}
        self.cmd("arm")  # A previous arm must not survive scheduler startup.

        def concurrent_next():
            self.assertEqual(self.status()["wait_seconds"], 0)
            self.cmd("next", code=2)
            self.cmd("next", "--hard", code=2)

        log = self.run_schedule(
            before_arm=concurrent_next,
            jumps=[start + 40, replay_at, first_early - 1, first_early,
                   second_early - 1, second_early, grant_at - 1, grant_at],
            requests=[
                (start, "next", params, reply({"gap": None}, retry="40")),
                (start + 40, "next", params, reply(status=429, retry="40")),
                (replay_at, "next", params, reply(receipt(1), retry=str(int(first_early - replay_at)))),
                (first_early, "beat", {"lease": str(UUID(int=1))}, reply({"lease": receipt(1)["lease"]})),
                (second_early, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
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
                         [("L-meta-1", first_early), ("L-meta-2", second_early), ("L-meta-3", None)])

    def test_status_distinguishes_retry_floor_early_renewal_and_due_renewal(self):
        first, _ = self.two_live_leases()
        self.assertEqual(self.status()["intake"]["blocker"], "disarmed")
        self.cmd("arm")
        self.now = first + 259  # One second before the two-lease reserve.
        self.assertIsNone(self.status()["intake"]["blocker"])
        self.now = first + 260  # Inclusive edge of the two-lease reserve.
        self.authorize(not_before=self.now + 5)
        self.assertEqual(self.status()["intake"], {
            "blocker": "retry_floor", "reconsider_at": self.now + 5, "gap": None,
        })
        self.advance()
        state = self.status()
        self.assertEqual(state["wait_seconds"], 0)
        self.assertEqual(state["intake"], {
            "blocker": "renewal_early", "reconsider_at": None, "gap": "L-meta-1",
        })
        self.now = first + 600
        self.assertEqual(self.status()["intake"], {
            "blocker": "renewal_due", "reconsider_at": None, "gap": "L-meta-1",
        })

    def test_schedule_reserves_to_recorded_expiry_when_normal_beat_is_not_earlier(self):
        expiry = self.now + desk.SPACING + desk.BEAT_INTERVAL
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        self.cmd("next", response=reply(data))
        self.advance()
        self.cmd("beat", "L-meta-1", response=reply({"lease": data["lease"]}))
        # This confirmed beat leaves the next normal beat exactly at expiry.
        self.now = expiry - 335  # Inclusive edge of the one-lease reserve.
        self.run_schedule(jumps=[expiry - 1], requests=[])
        self.assertEqual(self.status()["intake"], {
            "blocker": "renewal_reserve", "reconsider_at": expiry, "gap": "L-meta-1",
        })

    def test_schedule_reports_risk_then_expiry_without_repeating_or_sending(self):
        expiry = self.now + 1200
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        self.cmd("next", response=reply(data, retry="1260"))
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

    def test_schedule_never_replays_ambiguous_next_but_still_renews_both_leases(self):
        first, second = self.two_live_leases()
        start = self.now
        log = self.run_schedule(
            jumps=[first + 260, first + 600, second + 600, first + 800],
            requests=[
                (start, "next", {"handle": desk.HANDLE, "another": "1"}, TimeoutError("private-value")),
                (first + 600, "beat", {"lease": str(UUID(int=1))}, reply({"lease": receipt(1)["lease"]})),
                (second + 600, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
            ],
        )
        self.assertIn("uncertain", log)
        self.assertNotIn("private-value", log)
        state = self.status()
        item, = state["pending"]
        self.assertEqual((item["action"], item["gap"], item["sent"]), ("next", None, start))
        self.assertEqual([r["beat"] for r in state["active"]], [first + 600, second + 600])

    def test_schedule_fences_only_the_ambiguous_beat_and_intake(self):
        first, second = self.two_live_leases()
        early = first + 599
        self.now = early
        floor = early + desk.BACKOFF
        self.run_schedule(
            jumps=[first + 600, second + 600, floor, floor + 100],
            requests=[
                (early, "beat", {"lease": str(UUID(int=1))}, TimeoutError()),
                (floor, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
            ],
        )
        state = self.status()
        item, = state["pending"]
        self.assertEqual((item["action"], item["gap"], item["sent"]), ("beat", "L-meta-1", early))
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
            jumps=[self.now + 1, due - 1, due, due + 5, due + 73, due + 100],
            requests=[
                (due, "beat", {"lease": str(UUID(int=1))}, reply(status=410, retry="73")),
                (due + 73, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(6))),
            ],
        )
        self.assertIn("gone L-meta-1", log)
        self.assertIn("grant L-meta-6", log)
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual([r["gap"] for r in state["active"]], [f"L-meta-{n}" for n in range(2, 7)])

    def test_schedule_rechecks_authority_after_sleep(self):
        def park(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 2)
            (self.work / "authority.json").unlink()

        self.cmd("schedule", sleep=park, code=2)
        self.assertFalse(self.calls)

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
        self.cmd("arm")

        def received():
            item, = self.status()["pending"]
            self.assertEqual(item["action"], "next")
            self.cmd("next", code=2)  # lock is held across transport
            return reply(receipt(3), retry="250")

        with patch("desk.finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cmd("next", response=received)
        item, = self.status()["pending"]
        self.cmd("next", code=2)
        self.cmd("recover", item["id"])
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["wait_seconds"], 250)
        self.assertEqual(state["undispatched"], ["L-meta-3"])
        self.assertEqual(json.loads(Path(self.cmd("receipt", "L-meta-3")).read_bytes()), receipt(3))
        self.cmd("recover", item["id"], code=2)
        self.assertEqual(len(self.calls), 1)

    def test_lost_reply_external_evidence_and_independent_renewal(self):
        g = self.acquire(1)
        self.advance()
        self.cmd("next", response=TimeoutError("private-value"), code=2)
        item, = self.status()["pending"]
        self.cmd("recover", item["id"], code=2)
        self.advance()
        self.cmd("next", code=2)
        self.cmd("beat", g, response=reply({"lease": receipt(1)["lease"]}))
        for mismatch in ({"request": "wrong"}, {"action": "beat"}, {"handle": "other"}, {"gap": g},
                         {"source": ""}, {"observed_at": 1}, {"outcome": "guess"}):
            evidence = self.evidence(item, status=200, body=receipt(2), **mismatch)
            self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        evidence = self.evidence(item, status=200, body=receipt(2), retry_after="500")
        self.cmd("recover", item["id"], "--evidence", evidence)
        self.assertEqual(self.status()["wait_seconds"], 500)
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

    def test_server_failure_and_recovery_preserve_longest_retry_window(self):
        g = self.acquire(1)
        self.advance()
        self.cmd("next", response=reply({"error": "private"}, status=503, retry="500"), code=2)
        item, = self.status()["pending"]
        evidence = self.evidence(item, status=503, body={}, retry_after="900")
        self.cmd("recover", item["id"], "--evidence", evidence, code=2)
        self.assertEqual(self.status()["wait_seconds"], 900)
        self.cmd("beat", g, code=2)
        self.advance()
        (self.work / "authority.json").unlink()
        self.cmd("beat", g, code=2)
        self.cmd("release", g, "other", code=2)
        self.assertEqual(self.status()["active"][0]["gap"], g)
        self.assertEqual(len(self.calls), 2)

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
