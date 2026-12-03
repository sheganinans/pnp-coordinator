"""Offline scheduler recovery across a crash after capturing a desk reply."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import desk
from test_desk import StopSchedule, receipt, reply


class SavedReplyRecovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.now = 1_700_000_000.0
        authority = self.work / "authority.json"
        authority.write_text(json.dumps(dict(handle=desk.HANDLE, not_before=0, retired=[],
                                             handoff="offline fixture", worker_slots=5)))
        authority.chmod(0o600)
        for name, value in (("accepted", None), ("available", False), ("refresh", None)):
            guard = patch.object(desk.upstream, name, return_value=value)
            guard.start()
            self.addCleanup(guard.stop)

    def command(self, *args, transport=None, sleep=None, code=0):
        def no_transport(*_):
            self.fail("unexpected desk call")

        def stop(*_):
            raise StopSchedule

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = desk.main(args, work=self.work, clock=lambda: self.now,
                               transport=transport or no_transport, sleep=sleep or stop)
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def status(self):
        return json.loads(self.command("status")[0])

    def prepare_renewal(self):
        grant = receipt(1)
        self.command("next", transport=lambda *_: reply(grant))
        self.command("arm")
        self.now = datetime.fromisoformat(grant["lease"]["expires_at"]).timestamp() - desk.BEAT_INTERVAL
        return dict(grant["lease"], expires_at="2030-01-01T01:00:00Z")

    def interrupt_after_reply(self, response, lease):
        def original(action, params):
            self.assertEqual((action, params), ("beat", {"lease": lease["id"]}))
            return response

        with patch.object(desk, "finish", side_effect=sqlite3.OperationalError("injected write failure")) as finish:
            _, error = self.command("schedule", "--ordinary-only", transport=original, code=2)
            self.assertEqual(finish.call_count, 1)
        self.assertIn("state I/O failure", error)
        state = self.status()
        self.assertEqual(len(state["pending"]), 1)
        self.assertEqual(state["pending"][0]["status"], response.status)
        return state

    def test_restart_applies_ack_before_intake_without_replaying_renewal(self):
        lease = self.prepare_renewal()
        received = self.now
        before = self.interrupt_after_reply(reply({"lease": lease, "next_beat_s": 600}), lease)
        # Past the global spacing floor, intake would be eligible but for the saved ACK.
        self.now = before["not_before"]
        self.assertEqual(self.status()["intake"]["blocker"], "pending_request")
        intake = []

        def fresh_intake(action, params):
            self.assertEqual(action, "next")
            self.assertNotIn("lease", params)
            intake.append(params)
            self.assertEqual(self.status()["active"], [{"gap": "L-meta-1", "beat": received,
                             "expiry": datetime.fromisoformat(lease["expires_at"]).timestamp()}])
            return reply({"gap": None})

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--ordinary-only", transport=fresh_intake)
        self.assertEqual(len(intake), 1)
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.now = state["not_before"]
        self.assertIsNone(self.status()["intake"]["blocker"])

    def test_failed_incomplete_ambiguous_and_mismatched_replies_stay_pending(self):
        cases = ("failed", "incomplete", "ambiguous", "wrong lease")
        for case in cases:
            with self.subTest(case=case):
                # Each scenario starts with a separate private ledger.
                base = self.work
                self.work = base / case
                self.work.mkdir(mode=0o700)
                authority = self.work / "authority.json"
                authority.write_bytes((base / "authority.json").read_bytes())
                authority.chmod(0o600)
                try:
                    self.now = 1_700_000_000.0
                    lease = self.prepare_renewal()
                    body = json.dumps(lease).encode()
                    response = {
                        "failed": reply({"lease": lease}, status=500),
                        "incomplete": desk.Reply(200, None, None),
                        "ambiguous": desk.Reply(200, None, b'{"lease":null,"lease":' + body + b'}'),
                        "wrong lease": reply({"lease": receipt(2)["lease"]}),
                    }[case]
                    before = self.interrupt_after_reply(response, lease)
                    self.now = before["not_before"]
                    with self.assertRaises(StopSchedule):
                        self.command("schedule", "--ordinary-only")
                    after = self.status()
                    self.assertEqual(after["pending"], before["pending"])
                    self.assertEqual(after["active"], before["active"])
                    self.assertEqual(after["intake"]["blocker"], "pending_request")
                finally:
                    self.work = base

    def test_stop_keeps_ack_pending_and_does_not_replay(self):
        lease = self.prepare_renewal()
        before = self.interrupt_after_reply(reply({"lease": lease}), lease)
        with desk.writer(self.work) as db, db:
            desk._latch_stop(db, "a" * 40)
        self.now = before["not_before"]
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--ordinary-only")
        state = self.status()
        self.assertEqual(state["intake"]["blocker"], "upstream_stop")
        self.assertEqual(state["pending"], before["pending"])
        self.assertFalse(state["intake_armed"])

    def test_rejected_recovery_rolls_back_partial_writes(self):
        lease = self.prepare_renewal()
        before = self.interrupt_after_reply(reply({"lease": lease}), lease)
        self.now = before["not_before"]

        def reject_after_writing(db, req, *_args, **_kwargs):
            db.execute("UPDATE lease SET expiry=0,beat=0 WHERE id=?", (req["lease"],))
            db.execute("UPDATE request SET outcome='renewed' WHERE id=?", (req["id"],))
            raise desk.DeskError("injected rejection after partial writes")

        with patch.object(desk, "finish", side_effect=reject_after_writing) as finish:
            with self.assertRaises(StopSchedule):
                self.command("schedule", "--ordinary-only")
            self.assertEqual(finish.call_count, 1)
        after = self.status()
        self.assertEqual(after["pending"], before["pending"])
        self.assertEqual(after["active"], before["active"])
        self.assertEqual(after["intake"]["blocker"], "pending_request")
