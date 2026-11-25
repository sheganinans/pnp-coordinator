"""Offline command-flow tests. Every invocation injects a transport and a clock."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import formatdate
import io
import json
from pathlib import Path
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
        self.cmd("wait", code=2)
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
        self.cmd("wait", code=2)  # Full even though the last grant's floor is still ahead.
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

    def test_wait_retries_confirmed_no_grants_then_prints_one_grant(self):
        self.acquire(1)
        self.advance()
        replies = iter([reply({"gap": None}, retry="23"), reply(status=429, retry="47"),
                        reply(receipt(1), retry="61"), reply(receipt(2))])
        delays = []

        def sleep(seconds):
            self.assertLess(len(delays), 3, "unexpected fourth sleep")
            delays.append(seconds)
            self.now += seconds

        out = self.cmd("wait", response=lambda: next(replies), sleep=sleep)
        self.assertEqual(out, "grant L-meta-2")
        self.assertEqual(delays, [23, 47, 61])
        self.assertEqual(self.calls[1:], [("next", {"handle": desk.HANDLE, "another": "1"})] * 4)
        self.assertEqual([r["gap"] for r in self.status()["active"]], ["L-meta-1", "L-meta-2"])

    def test_wait_keeps_intake_exclusive_but_release_can_extend_floor(self):
        gap = self.acquire(1)
        self.authorize(not_before=self.now + 31)
        delays = []

        def sleep(seconds):
            self.assertEqual(seconds, (31, 73)[len(delays)])
            delays.append(seconds)
            self.now += seconds
            if len(delays) == 1:
                self.assertEqual(self.status()["wait_seconds"], 0)
                # The floor has passed, so it cannot mask a missing intake lock.
                self.cmd("wait", code=2)
                self.cmd("next", code=2)
                self.cmd("release", gap, "other", response=reply({"released": gap, "reason": "other"}, retry="73"))

        self.assertEqual(self.cmd("wait", response=reply(receipt(2)), sleep=sleep), "grant L-meta-2")
        self.assertEqual(delays, [31, 73])
        self.assertEqual([action for action, _ in self.calls], ["next", "release", "next"])
        self.assertEqual(self.calls[-1][1], {"handle": desk.HANDLE})

    def test_wait_rechecks_authority_after_sleep(self):
        self.authorize(not_before=self.now + 15)

        def park(seconds):
            self.assertEqual(seconds, 15)
            self.now += seconds
            (self.work / "authority.json").unlink()

        self.cmd("wait", sleep=park, code=2)
        self.assertFalse((self.work / "authority.json").exists())
        self.assertFalse(self.calls)

    def test_wait_preserves_expired_grant_without_retrying(self):
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(self.now - 1, timezone.utc).isoformat()
        self.assertEqual(self.cmd("wait", response=reply(data), code=1), "grant L-meta-1")
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE})])
        self.assertEqual([r["gap"] for r in self.status()["active"]], ["L-meta-1"])

    def test_wait_stops_on_uncertainty_and_refuses_existing_pending_request(self):
        self.cmd("wait", response=TimeoutError(), code=2)
        item, = self.status()["pending"]
        self.assertEqual(item["action"], "next")
        self.cmd("wait", code=2)
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE})])
        self.assertEqual(self.status()["pending"], [item])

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
        self.assertEqual(self.status()["wait_seconds"], 250)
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
