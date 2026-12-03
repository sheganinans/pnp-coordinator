"""Offline scheduler recovery with crashes, hot journals and lock contention."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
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

    def immediate_busy(self):
        connect = sqlite3.connect

        def nonblocking(*args, **kwargs):
            kwargs["timeout"] = 0
            return connect(*args, **kwargs)

        return patch.object(desk.sqlite3, "connect", nonblocking)

    def test_capture_and_apply_commit_contention_keep_one_post_and_exact_reply(self):
        lease = self.prepare_renewal()
        received = self.now
        response = desk.Reply(200, None, json.dumps({"lease": lease}, indent=2).encode() + b"\n")
        path = self.work / "desk" / "state.sqlite3"
        calls, blocked = [], []
        real_finish = desk.finish
        apply_blocked = False
        with closing(sqlite3.connect(path)) as reader:
            def block_commit():
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM lease").fetchone()

            def transport(action, params):
                calls.append(action)
                if calls == ["beat"]:
                    self.assertEqual(params, {"lease": lease["id"]})
                    block_commit()
                    return response
                self.assertEqual(calls, ["beat", "next"])
                self.assertEqual(self.status()["active"][0]["beat"], received)
                return reply({"gap": None})

            def finish(db, req, *args, **kwargs):
                nonlocal apply_blocked
                if req["action"] == "beat" and not apply_blocked:
                    apply_blocked = True
                    block_commit()
                return real_finish(db, req, *args, **kwargs)

            def advance(delay):
                if reader.in_transaction:
                    self.assertEqual(delay, desk._SQLITE_RETRY_DELAY)
                    blocked.append(reader.execute(
                        "SELECT received,status,body,outcome FROM request WHERE action='beat'"
                    ).fetchone())
                    reader.rollback()
                elif calls == ["beat"]:
                    self.now = received + desk.SPACING
                else:
                    raise StopSchedule

            with self.immediate_busy(), patch.object(desk, "finish", finish), self.assertRaises(StopSchedule):
                self.command("schedule", "--ordinary-only", transport=transport, sleep=advance)

            saved = reader.execute(
                "SELECT received,status,body,outcome FROM request WHERE action='beat'"
            ).fetchall()
        self.assertEqual(blocked, [(None, None, None, None), (received, 200, response.body, None)])
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0][:3], (received, 200, response.body))
        self.assertTrue(saved[0][3].startswith("renewed "))
        self.assertEqual(calls, ["beat", "next"])
        self.assertEqual(self.status()["pending"], [])

    def test_busy_saved_reply_is_retried_after_restart_not_marked_rejected(self):
        lease = self.prepare_renewal()
        received = self.now
        self.interrupt_after_reply(reply({"lease": lease}), lease)
        self.command("disarm")
        self.now += desk.SPACING
        real_finish = desk.finish
        attempts = 0
        with closing(sqlite3.connect(self.work / "desk" / "state.sqlite3")) as reader:
            def finish(*args, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    reader.execute("BEGIN")
                    reader.execute("SELECT count(*) FROM lease").fetchone()
                return real_finish(*args, **kwargs)

            def advance(delay):
                if not reader.in_transaction:
                    raise StopSchedule
                self.assertEqual(delay, desk._SQLITE_RETRY_DELAY)
                reader.rollback()

            with self.immediate_busy(), patch.object(desk, "finish", finish), self.assertRaises(StopSchedule):
                self.command("schedule", "--ordinary-only", sleep=advance)
        self.assertEqual(attempts, 2)
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["active"][0]["beat"], received)

    def test_scheduler_status_rolls_back_a_hot_journal_without_a_restart(self):
        self.command("disarm")
        path = self.work / "desk" / "state.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("CREATE TABLE spill (value BLOB)")
            db.executemany("INSERT INTO spill VALUES (zeroblob(8192))", [()] * 64)
        journal = path.with_name(path.name + "-journal")
        reads = 0

        def advance(_delay):
            nonlocal reads
            reads += 1
            if reads > 1:
                raise StopSchedule
            subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=4')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE intake SET armed=1')
db.execute('UPDATE spill SET value=randomblob(8192)')
os._exit(0)
""", str(path)], check=True, timeout=5)
            self.assertTrue(journal.exists())
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                with self.assertRaises(sqlite3.OperationalError) as error:
                    db.execute("SELECT * FROM intake").fetchone()
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY_ROLLBACK)

        with self.assertRaises(StopSchedule):
            self.command("schedule", "--ordinary-only", sleep=advance)
        self.assertEqual(reads, 2)
        self.assertFalse(journal.exists())
        self.assertFalse(self.status()["intake_armed"])
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM spill WHERE value=zeroblob(8192)").fetchone()[0], 64)

    def test_corruption_is_fatal_not_a_retry_or_empty_status(self):
        self.command("disarm")
        path = self.work / "desk" / "state.sqlite3"
        path.write_bytes(b"not an sqlite ledger" * 32)
        with self.assertRaises(sqlite3.DatabaseError) as error:
            desk.status(self.work, self.now)
        self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_NOTADB)
        _, error = self.command("schedule", "--ordinary-only", code=2)
        self.assertIn(f"code={sqlite3.SQLITE_NOTADB}", error)
