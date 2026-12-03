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

    def restart_take(self, *, quarantine=False, response=None):
        self.command("arm")
        if quarantine:
            def timeout(*_):
                raise TimeoutError

            with self.assertRaises(StopSchedule):
                self.command("schedule", "--proof-default", transport=timeout)
            self.now = self.status()["not_before"]
        original = response or reply({"error": desk._RESTART_TAKE_ERROR, "retry_after_s": 2}, status=503)
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=lambda *_: original)
        state = self.status()
        self.now = state["not_before"]
        return state["pending"][-1]["id"], original

    def test_recovery_returns_exact_wrong_kind_and_keeps_other_unknown_take(self):
        original, failed = self.restart_take(quarantine=True)
        [quarantine] = self.status()["quarantined_intake"]
        value = receipt(3, "hard")
        value["lease"]["terms"]["kind"] = "value"
        value["gap"] = {"id": "L-meta-3", "kind": "value", "level": "hard", "imports": [],
                        "file_form": "lean/PEqualNP/Outside/V_meta_3__k<k>.lean",
                        "template": "True ∨ (@@VALUE@@ = 0)", "value_holes": 1, "value_max": 5}
        value["holding"] = 1
        grant = reply(value)
        token = value["lease"]["id"]
        calls = []

        def transport(action, params):
            calls.append((action, params))
            if action == "next":
                with desk._journal(self.work / "desk") as db:
                    linked, = db.execute("""
                        SELECT r.outcome,r.status,k.original FROM request r
                        JOIN intake_restart_readback k ON k.request=r.id
                    """)
                self.assertEqual(tuple(linked), (None, None, original))
                return grant
            self.assertEqual(self.status()["undispatched"], [])
            self.assertEqual([row["gap"] for row in self.status()["active"]], ["L-meta-3"])
            return reply({"released": "L-meta-3", "reason": "wrong_kind"})

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=transport)
        self.assertEqual(calls, [
            ("next", {"handle": desk.HANDLE}), ("release", {"lease": token, "reason": "wrong_kind"}),
        ])
        self.assertEqual([row["id"] for row in self.status()["pending"]], [quarantine])
        self.assertEqual(self.status()["active"], [])
        with desk.writer(self.work) as db:
            before = db.execute("SELECT status,body,outcome,evidence FROM request WHERE id=?", (original,)).fetchone()
            self.assertEqual(tuple(before)[:3], (503, failed.body, "holdings_observed"))
            observed = json.loads(before["evidence"])
            self.assertEqual(observed["original_outcome"], "unknown")
            self.assertEqual(db.execute("SELECT body FROM request WHERE id=?",
                                        (observed["recovery_request"],)).fetchone()[0], grant.body)
            self.assertEqual(db.execute("SELECT closed FROM lease WHERE id=?", (token,)).fetchone()[0],
                             "wrong_kind")
        self.now = self.status()["not_before"]

        def fresh(action, params):
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE, "kind": "prove", "another": "1"}))
            return reply({"gap": None})

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=fresh)

    def test_recovery_reads_each_known_generation_before_unqualified_take(self):
        first, second = receipt(1), receipt(2)
        for grant in (first, second):
            self.command("next", transport=lambda *_: reply(grant))
            self.now = self.status()["not_before"]
        original, _ = self.restart_take()

        def observe(grant):
            def transport(action, params):
                lease = grant["lease"]
                self.assertEqual((action, params), ("lease", {"id": lease["id"]}))
                return reply({"lease": lease["id"], "gap": grant["gap"]["id"], "handle": desk.HANDLE,
                              "live": True, "terms": lease["terms"]})
            return transport

        for grant in (first, second):
            with self.assertRaises(StopSchedule):
                self.command("schedule", "--proof-default", transport=observe(grant))
            self.now = self.status()["not_before"]

        def recovered(action, params):
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE}))
            return reply(first | {"holding": 2})

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=recovered)
        self.assertEqual(self.status()["pending"], [])
        self.assertEqual(len(self.status()["active"]), 2)
        with desk.writer(self.work) as db:
            self.assertEqual([row[0] for row in db.execute("""
                SELECT r.outcome FROM request r JOIN intake_restart_readback k ON k.request=r.id
                WHERE k.original=? ORDER BY r.rowid
            """, (original,))], ["restart_lease_observed", "restart_lease_observed", "already_held"])

    def test_captured_recovery_applies_locally_after_interruption(self):
        original, _ = self.restart_take()

        def recover(action, params):
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE}))
            return reply({"gap": None, "holding": 0})

        with patch.object(desk, "finish", side_effect=sqlite3.OperationalError("injected write failure")):
            self.command("schedule", "--proof-default", transport=recover, code=2)
        self.assertEqual([row["status"] for row in self.status()["pending"]], [503, 200])
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.assertEqual(self.status()["pending"], [])
        with desk.writer(self.work) as db:
            self.assertEqual(db.execute("SELECT outcome FROM request WHERE id=?", (original,)).fetchone()[0],
                             "holdings_observed")

    def test_recovery_timeout_is_not_quarantined_or_repeated(self):
        original, _ = self.restart_take()

        def timeout(action, params):
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE}))
            raise TimeoutError

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=timeout)
        old, recovery = self.status()["pending"]
        self.assertEqual((old["id"], recovery["status"]), (original, None))
        self.assertEqual(self.status().get("quarantined_intake", []), [])
        self.now += 2 * desk.REQUEST_TIMEOUT
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.assertEqual(self.status()["pending"], [old, recovery])

    def test_recovery_stop_drain_and_disarm_prevent_send(self):
        original, _ = self.restart_take()
        self.command("drain")
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.command("undrain")
        self.command("disarm")
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE intake SET armed=1")
            desk._latch_stop(db, "a" * 40)
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.assertEqual([row["id"] for row in self.status()["pending"]], [original])

    def test_recovery_rejects_conflicting_restart_response_without_probe(self):
        response = reply({"error": desk._RESTART_TAKE_ERROR, "retry_after_s": 2, "lease": None}, status=503)
        original, _ = self.restart_take(response=response)
        self.now += desk.REQUEST_TIMEOUT
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.assertEqual([row["id"] for row in self.status()["pending"]], [original])

    def test_recovery_obeys_capacity_and_address_backpressure(self):
        self.command("next", transport=lambda *_: reply(receipt(1)))
        self.now = self.status()["not_before"]
        self.restart_take()
        authority = self.work / "authority.json"
        fields = json.loads(authority.read_text())
        authority.write_text(json.dumps(fields | {"worker_slots": 1}))
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        authority.write_text(json.dumps(fields))

        def throttle(action, params):
            self.assertEqual((action, params), ("next", {"handle": desk.HANDLE}))
            return reply({"gap": None, "retry_after_s": 90}, status=429)

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=throttle)
        self.assertEqual(self.status()["address_retry_at"], self.now + 90)
        self.now += 89
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.now += 1
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=throttle)

    def test_recovery_does_not_infer_an_empty_inventory_from_a_pause(self):
        original, _ = self.restart_take()
        paused = reply({"gap": None, "holding": 0, "paused": True})
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default", transport=lambda *_: paused)
        self.now += 2 * desk.REQUEST_TIMEOUT
        with self.assertRaises(StopSchedule):
            self.command("schedule", "--proof-default")
        self.assertEqual([row["id"] for row in self.status()["pending"]], [original])
