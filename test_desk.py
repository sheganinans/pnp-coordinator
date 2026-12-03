"""Offline command-flow tests. Every invocation injects a transport and a clock."""
from concurrent.futures import Future
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import formatdate
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID
from urllib.parse import parse_qs, urlsplit

import desk
import research_signal


def receipt(n, level="solid"):
    stem = f"L_meta_{n}"
    return {"gap": {"id": f"L-meta-{n}", "file": f"lean/PEqualNP/Outside/{stem}.lean",
                    "module": f"PEqualNP.Outside.{stem}", "imports": [], "statement": "True",
                    "context": "A sketched proof", "dead": ["old idea"]},
            "lease": {"id": str(UUID(int=n)), "expires_at": "2030-01-01T00:00:00Z",
                      "renew": f"/desk/beat?lease={UUID(int=n)}",
                      "terms": {"kind": "prove", "level": level}}}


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
        data = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff="confirmed offline fixture",
                    worker_slots=5)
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

    def run_schedule(self, *, jumps, requests, before_arm=None, ordinary_only=True, arm=True, level="solid",
                     proof_default=False):
        jumps, requests = iter(jumps), iter(requests)
        starting = not self.status()["intake_armed"]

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
            when, wanted, wanted_params, *_ = expected
            if wanted == "next" and "hard" not in wanted_params and not proof_default:
                wanted_params = wanted_params | {"kind": "prove", "level": level}
            self.assertEqual(observed, (when, wanted, wanted_params))
            response = expected[3]
            self.calls.append((action, params.copy()))
            if isinstance(response, BaseException):
                raise response
            return response() if callable(response) else response

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(StopSchedule):
            selection = ["--proof-default"] if proof_default else ["--level", level]
            desk.main(["schedule", *selection, *(["--ordinary-only"] if ordinary_only else [])],
                      work=self.work, clock=lambda: self.now, transport=transport, sleep=sleep)
        self.assertIsNone(next(requests, None), "scheduler skipped an expected request")
        log = out.getvalue() + err.getvalue()
        self.assertIn("scheduler ready", log)
        for _, params in self.calls:
            if "lease" in params:
                self.assertNotIn(params["lease"], log)
        return log

    def research_repo(self):
        # Keep the real accepted-ref and receipt checks, never refresh a network ref.
        for name, result in (("available", False), ("refresh", None)):
            guard = patch.object(desk.upstream, name, return_value=result)
            guard.start()
            self.addCleanup(guard.stop)
        _, git = self.proof_repo()
        git("commit", "--allow-empty", "-qm", "Synthetic accepted pin")
        git("update-ref", desk.upstream.UPSTREAM_REF, "HEAD")
        self.research_receipts = self.work / "research-receipts"
        self.research_receipts.mkdir(mode=0o700)
        return git

    def select_research(self, signal):
        path = self.research_receipts / "enabled"
        path.write_text(signal + "\n", encoding="ascii")
        path.chmod(0o600)

    def research_offer(self, n, git):
        source = b"-- Synthetic scheduler fixture; not a proof.\n"
        body = receipt(n)
        gap = body["gap"]
        gap.update(kind="prove", posted_at="2023-11-13T00:00:00Z", imports=["Mathlib", "Mathlib.Data.Nat.Basic"])
        pin = git("rev-parse", "HEAD")
        row = dict(schema=research_signal.SCHEMA, unit=gap["id"], generation="000001",
                   source_pin=pin, proof_pin=pin, kind="prove", path=gap["file"], module=gap["module"],
                   posted_at=gap["posted_at"], imports=gap["imports"], bytes=len(source),
                   statement_sha256=sha256(gap["statement"].encode()).hexdigest(),
                   source_sha256=sha256(source).hexdigest(),
                   verdict=f"ACCEPTED (check): {gap['module']}; axioms []")
        row["id"] = research_signal.signal_id(row)
        research_signal.receive(self.research_receipts, 1024 * 1024,
                                io.BytesIO(research_signal.canonical(row) + b"\n" + source))
        self.select_research(row["id"])
        return row, body

    def rewrite_research_header(self, signal, row):
        db = sqlite3.connect(self.research_receipts / "received.sqlite3")
        try:
            with db:
                db.execute("UPDATE received SET header=? WHERE id=?", (research_signal.canonical(row), signal))
        finally:
            db.close()

    def test_research_schedule_runs_release_due_beat_then_ready_before_ordinary(self):
        _, second = self.two_live_leases()
        git = self.research_repo()
        row, body = self.research_offer(3, git)
        self.now = start = second + desk.BEAT_INTERVAL
        self.cmd("queue-release", "L-meta-1", "other")
        self.cmd("arm")
        params = {"handle": desk.HANDLE, "kind": "prove", "another": "1"}

        def exact_response():
            # The request and immutable policy must be durable before transport.
            with desk._journal(self.work / "desk") as db:
                attempt, = db.execute("""SELECT s.header,s.lease,r.gap,r.lease,r.outcome,i.mode,p.request
                    FROM research_intake s JOIN request r ON r.id=s.request
                    JOIN request_intake i ON i.request=r.id JOIN request_proof_default p ON p.request=r.id""")
                self.assertEqual(tuple(attempt)[:-1],
                                 (research_signal.canonical(row), None, row["unit"], None, None, "named"))
            return reply(body)

        self.run_schedule(proof_default=True, jumps=[start + 5, start + 10, start + 25], requests=[
            (start, "release", {"lease": receipt(1)["lease"]["id"], "reason": "other"},
             reply({"released": "L-meta-1", "reason": "other"})),
            (start + 5, "beat", {"lease": receipt(2)["lease"]["id"]}, reply({"lease": receipt(2)["lease"]})),
            (start + 10, "next", params | {"gap": row["unit"], "have": "proof"}, exact_response),
            (start + 25, "next", params, reply({"gap": None})),
        ])
        self.assertCountEqual([r["gap"] for r in self.status()["active"]], ["L-meta-2", row["unit"]])
        self.cmd("dispatched", row["unit"], code=2)
        with desk.writer(self.work) as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT signal,lease FROM research_intake")],
                             [(row["id"], body["lease"]["id"])])
            self.assertIsNone(db.execute("SELECT 1 FROM dispatched").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='named_intent'").fetchone())

    def test_research_skips_held_fenced_and_corrupt_targets_and_never_changes_other_modes(self):
        git = self.research_repo()
        self.acquire(1)
        held, _ = self.research_offer(1, git)
        fenced, _ = self.research_offer(2, git)
        corrupt, _ = self.research_offer(3, git)
        ready, _ = self.research_offer(4, git)
        self.authorize(legacy_fences={"another": False, "leases": [], "publication_gaps": [fenced["unit"]]})
        self.rewrite_research_header(corrupt["id"], corrupt | {"path": ready["path"]})
        self.advance()
        self.cmd("next", "--hard", response=reply({"gap": None}), code=1)
        params = {"handle": desk.HANDLE, "another": "1"}
        self.assertEqual(self.calls[-1], ("next", params | {"hard": "1"}))
        self.advance()
        self.run_schedule(jumps=[], requests=[(self.now, "next", params, reply({"gap": None}))])
        self.advance()
        params |= {"kind": "prove"}
        for unavailable in (held, fenced, corrupt):
            self.select_research(unavailable["id"])
            self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", params, reply({"gap": None}))])
            self.advance()
        self.select_research(ready["id"])
        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", params | {"gap": ready["unit"], "have": "proof"}, reply({"gap": None})),
        ])
        self.advance()
        self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", params, reply({"gap": None}))])
        with desk.writer(self.work) as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT signal,lease FROM research_intake")],
                             [(ready["id"], None)])

    def test_research_pilot_uses_one_exact_signal_and_never_falls_back_to_another(self):
        git = self.research_repo()
        other, _ = self.research_offer(3, git)
        selected, _ = self.research_offer(5, git)
        ordinary = {"handle": desk.HANDLE, "kind": "prove"}
        empty = reply({"gap": None})
        for invalid in (research_signal.COMMAND, selected["id"].upper(), selected["id"] + "\n" + other["id"]):
            self.select_research(invalid)
            self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", ordinary, empty)])
            self.advance()
        self.select_research(selected["id"])
        exact = ordinary | {"gap": selected["unit"], "have": "proof"}
        self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", exact, empty)])
        self.advance()
        self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", ordinary, empty)])
        self.advance()
        self.select_research(other["id"])
        self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", ordinary, empty)])
        self.assertIsNotNone(research_signal.artifact(self.work, other["id"]))
        with desk.writer(self.work) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT signal FROM research_intake")], [selected["id"]])

    def test_disabling_research_after_eligibility_checks_does_not_take_the_artifact(self):
        row, _ = self.research_offer(5, self.research_repo())
        ready = research_signal.ready

        def disable(work, signal, *, excluded):
            result = ready(work, signal, excluded=excluded)
            self.assertIsNotNone(result)
            (self.research_receipts / "enabled").unlink()
            return result

        with patch.object(research_signal, "ready", side_effect=disable):
            self.run_schedule(proof_default=True, jumps=[], requests=[
                (self.now, "next", {"handle": desk.HANDLE, "kind": "prove"}, reply({"gap": None})),
            ])
        self.assertIsNotNone(research_signal.artifact(self.work, row["id"]))
        with desk.writer(self.work) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM research_intake WHERE signal=?", (row["id"],)).fetchone())

    def test_research_does_not_bypass_isolated_ordinary_take_fence(self):
        git = self.research_repo()
        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove"}, TimeoutError()),
        ])
        row, _ = self.research_offer(5, git)
        self.advance()
        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove", "another": "1"}, reply({"gap": None})),
        ])
        self.assertEqual(len(self.status()["quarantined_intake"]), 1)
        with desk.writer(self.work) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM research_intake WHERE signal=?", (row["id"],)).fetchone())

    def test_research_duplicate_ack_fields_keep_raw_response_pending(self):
        row, body = self.research_offer(5, self.research_repo())
        raw = b'{"gap":null,' + reply(body).body[1:]
        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove",
                                "gap": row["unit"], "have": "proof"}, desk.Reply(200, None, raw)),
        ])
        [pending] = self.status()["pending"]
        self.assertEqual(self.status()["active"], [])
        self.cmd("recover", pending["id"], code=2)
        with desk.writer(self.work) as db:
            stored = db.execute("SELECT body,outcome FROM request WHERE id=?", (pending["id"],)).fetchone()
            self.assertEqual(tuple(stored), (raw, None))

    def test_uncertain_research_charges_the_fifth_slot_and_recovers_without_reissue(self):
        for n in range(1, 5):
            self.acquire(n)
        git = self.research_repo()
        row, body = self.research_offer(5, git)
        self.advance()
        start = self.now
        self.run_schedule(proof_default=True, jumps=[start + 15], requests=[
            (start, "next", {"handle": desk.HANDLE, "kind": "prove", "another": "1",
                             "gap": row["unit"], "have": "proof"}, TimeoutError()),
        ])
        [pending] = self.status()["pending"]
        self.assertEqual(self.status()["intake"]["blocker"], "pending_request")
        self.cmd("quarantine-next", pending["id"], code=2)
        self.run_schedule(proof_default=True, jumps=[start + 45], requests=[])
        evidence = self.evidence(pending, status=200, body=body)
        self.cmd("recover", pending["id"], "--evidence", evidence)
        self.assertEqual(len(self.status()["active"]), 5)
        self.assertEqual(self.status()["pending"], [])
        self.run_schedule(proof_default=True, jumps=[start + 60], requests=[])
        self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")

    def test_research_mismatched_reply_is_captured_and_recovery_keeps_original_header(self):
        git = self.research_repo()
        row, body = self.research_offer(5, git)
        wrong_body = body | {"gap": body["gap"] | {"imports": list(reversed(body["gap"]["imports"]))}}
        wrong = reply(wrong_body)
        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove",
                                "gap": row["unit"], "have": "proof"}, wrong),
        ])
        [pending] = self.status()["pending"]
        self.assertEqual(self.status()["active"], [])
        self.cmd("recover", pending["id"], code=2)
        evidence = self.evidence(pending, status=200, body=body)
        # A self-consistent replacement for the same ID cannot reinterpret the take.
        self.rewrite_research_header(row["id"], row | {"imports": wrong_body["gap"]["imports"]})
        self.cmd("recover", pending["id"], code=2)
        self.cmd("recover", pending["id"], "--evidence", evidence, code=2)
        self.assertEqual(self.status()["pending"], [pending])
        self.rewrite_research_header(row["id"], row)
        # Even with the original manifest restored, a replacement response
        # cannot rewrite the known wrong grant into a publishable generation.
        self.cmd("recover", pending["id"], "--evidence", evidence, code=2)
        inactive = self.evidence(pending, outcome="inactive", affected_gap=body["gap"]["id"],
                                 affected_lease=body["lease"]["id"])
        self.cmd("recover", pending["id"], "--evidence", inactive)
        with desk.writer(self.work) as db:
            attempt, = db.execute("""SELECT r.body,r.outcome,s.header,s.lease
                FROM request r JOIN research_intake s ON s.request=r.id""")
            self.assertEqual(tuple(attempt), (wrong.body, "inactive", research_signal.canonical(row), None))
        self.assertEqual(self.status()["active"], [])

    def test_matching_research_reply_waits_if_its_source_disappears_after_send(self):
        git = self.research_repo()
        row, body = self.research_offer(5, git)
        response = reply(body)
        ledger = self.research_receipts / "received.sqlite3"
        moved = ledger.with_suffix(".offline")

        def exact_response():
            ledger.rename(moved)
            return response

        self.run_schedule(proof_default=True, jumps=[], requests=[
            (self.now, "next", {"handle": desk.HANDLE, "kind": "prove",
                                "gap": row["unit"], "have": "proof"}, exact_response),
        ])
        [pending] = self.status()["pending"]
        self.assertEqual(self.status()["active"], [])
        self.cmd("recover", pending["id"], code=2)
        self.advance()
        self.run_schedule(proof_default=True, jumps=[], requests=[])
        moved.rename(ledger)
        self.cmd("recover", pending["id"])
        self.assertEqual(self.status()["pending"], [])
        self.assertEqual([r["gap"] for r in self.status()["active"]], [row["unit"]])

    def test_default_prove_selects_prove_at_all_levels_without_hard_fallback(self):
        start = self.now
        params = {"handle": desk.HANDLE, "kind": "prove"}
        another = params | {"another": "1"}
        levels = ("warmup", "solid", "hard", "open")
        self.run_schedule(proof_default=True, ordinary_only=False, jumps=[start + 15 * n for n in range(1, 5)],
                          requests=[(start + 15 * i, "next", params if not i else another,
                                     reply(receipt(i + 1, level))) for i, level in enumerate(levels)]
                                   + [(start + 60, "next", another, reply({"gap": None}))])
        self.assertEqual({row["gap"] for row in self.status()["active"]},
                         {f"L-meta-{i}" for i in range(1, 5)})

    def test_default_prove_fileless_value_requires_exact_inactivity_and_never_dispatches(self):
        body = receipt(1, "open")
        body["gap"] = {"id": body["gap"]["id"], "kind": "value", "value_max": 16, "value_holes": 2,
                       "template": "@@VALUE@@ = @@VALUE@@", "file_form": "lean/PEqualNP/Outside/V_meta_1__k<k>.lean"}
        body["lease"]["terms"]["kind"] = "value"
        params = {"handle": desk.HANDLE, "kind": "prove"}
        self.run_schedule(proof_default=True, jumps=[], requests=[(self.now, "next", params, reply(body))])
        [pending] = self.status()["pending"]
        self.cmd("recover", pending["id"], code=2)
        self.cmd("recover", pending["id"], "--evidence", self.evidence(pending, outcome="not_applied"), code=2)
        wrong = self.evidence(pending, outcome="inactive", affected_lease=str(UUID(int=2)),
                              affected_gap=body["gap"]["id"])
        self.cmd("recover", pending["id"], "--evidence", wrong, code=2)
        self.assertEqual((self.status()["pending"], self.status()["active"]), ([pending], []))
        exact = self.evidence(pending, outcome="inactive", affected_lease=body["lease"]["id"],
                              affected_gap=body["gap"]["id"])
        self.cmd("recover", pending["id"], "--evidence", exact)
        self.assertEqual((self.status()["pending"], self.status()["active"]), ([], []))
        with desk.writer(self.work) as db:
            row = db.execute("SELECT status,body,outcome FROM request WHERE id=?", (pending["id"],)).fetchone()
            self.assertEqual((row[0], json.loads(row[1]), row[2]), (200, body, "inactive"))
            self.assertIsNone(db.execute("SELECT id FROM lease WHERE id=?", (body["lease"]["id"],)).fetchone())
        self.assertEqual(self.calls, [("next", params)])

    def test_default_prove_requires_exact_inactivity_for_a_captured_alias(self):
        body = {"gap": None, "gap_id": "L-meta-1", "lease_id": str(UUID(int=1))}
        self.run_schedule(proof_default=True, jumps=[],
                          requests=[(self.now, "next", {"handle": desk.HANDLE, "kind": "prove"}, reply(body))])
        [pending] = self.status()["pending"]
        wrong = self.evidence(pending, outcome="inactive", affected_lease=str(UUID(int=2)), affected_gap="L-meta-1")
        self.cmd("recover", pending["id"], "--evidence", wrong, code=2)
        self.assertEqual(self.status()["pending"], [pending])
        exact = self.evidence(pending, outcome="inactive", affected_lease=body["lease_id"], affected_gap=body["gap_id"])
        self.cmd("recover", pending["id"], "--evidence", exact)
        self.assertEqual((self.status()["pending"], self.status()["active"]), ([], []))
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove"})])

    def test_default_prove_does_not_accept_a_same_token_different_level(self):
        gap = self.acquire(1)
        self.advance()
        expected = {"handle": desk.HANDLE, "another": "1", "kind": "prove"}
        self.run_schedule(proof_default=True, jumps=[],
                          requests=[(self.now, "next", expected, reply(receipt(1, "hard")))])
        self.assertEqual([row["gap"] for row in self.status()["active"]], [gap])
        [pending] = self.status()["pending"]
        self.cmd("recover", pending["id"], code=2)
        with desk.writer(self.work) as db:
            saved = db.execute("SELECT receipt FROM lease WHERE gap=?", (gap,)).fetchone()[0]
        self.assertEqual(json.loads(saved), receipt(1))

    def test_selected_schedule_admits_exact_warmup_and_another_is_only_capacity(self):
        start = self.now
        self.run_schedule(level="warmup", jumps=[start + 15], requests=[
            (start, "next", {"handle": desk.HANDLE}, reply(receipt(1, "warmup"))),
            (start + 15, "next", {"handle": desk.HANDLE, "another": "1"},
             reply({"gap": None, "nearest": {"level": "solid"}})),
        ])
        self.assertEqual([row["gap"] for row in self.status()["active"]], ["L-meta-1"])
        with desk.writer(self.work) as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT s.level,r.outcome FROM request_ordinary_level s JOIN request r ON r.id=s.request "
                "ORDER BY r.rowid"
            )], [("warmup", "grant L-meta-1"), ("warmup", "empty")])

    def test_wrong_selected_grant_preserved_not_admitted_or_replayed(self):
        body = receipt(1, "hard")
        self.cmd("next", response=reply(body), code=2)
        self.assertEqual(self.status()["active"], [])
        [pending] = self.status()["pending"]
        self.cmd("next", "--level", "warmup", code=2)
        with desk.writer(self.work) as db:
            row = db.execute(
                "SELECT s.level,r.status,r.body,r.outcome FROM request_ordinary_level s "
                "JOIN request r ON r.id=s.request WHERE r.id=?", (pending["id"],)
            ).fetchone()
        self.assertEqual((row[0], row[1], json.loads(row[2]), row[3]), ("solid", 200, body, None))
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove", "level": "solid"})])

    def test_selected_null_gap_with_grant_identity_stays_pending(self):
        self.cmd("next", response=reply({"gap": None, "lease_id": str(UUID(int=1))}), code=2)
        self.assertEqual(self.status()["active"], [])
        self.assertEqual(self.status()["intake"]["blocker"], "pending_request")
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove", "level": "solid"})])

    def test_legacy_capacity_and_lease_fence_survive_an_empty_successor(self):
        token = str(UUID(int=1))
        self.authorize(retired=[token], legacy_fences={
            "another": True, "leases": [token], "publication_gaps": [],
        })
        self.cmd("schedule", code=2)  # No legacy ordinary-then-hard scheduler.
        self.cmd("next", "--hard", code=2)
        self.cmd("next", response=reply(receipt(1)), code=2)
        self.assertEqual(self.calls, [("next", {
            "handle": desk.HANDLE, "another": "1", "kind": "prove", "level": "solid",
        })])
        self.assertEqual(self.status()["active"], [])
        [row] = self.status()["pending"]
        self.assertEqual((row["action"], row["status"]), ("next", 200))
        self.assertEqual(self.status()["queued_releases"], [])

    def test_fresh_publication_fenced_grant_is_released_before_dispatch(self):
        gap = "L-meta-1"
        self.authorize(legacy_fences={"another": True, "leases": [], "publication_gaps": [gap]})
        self.cmd("next", response=reply(receipt(1)), code=1)
        self.assertEqual(self.status()["queued_releases"], [{"gap": gap, "reason": "other"}])
        self.cmd("receipt", gap, code=2)
        self.cmd("dispatched", gap, code=2)
        with patch.object(desk.upstream, "terminal_step") as step:
            self.cmd("check-step", gap, code=2)
            step.assert_not_called()
        self.run_schedule(arm=False, jumps=[], requests=[
            (self.now, "release", {"lease": str(UUID(int=1)), "reason": "other"},
             reply({"released": gap, "reason": "other"})),
        ])
        self.assertEqual(self.status()["active"], [])
        self.assertEqual(self.status()["queued_releases"], [])
        self.advance()
        self.assertEqual(self.cmd("next", response=reply(receipt(2))), "grant L-meta-2")
        self.assertEqual(self.status()["undispatched"], ["L-meta-2"])

    def test_missing_retired_id_in_an_inherited_fence_refuses_authority(self):
        self.authorize(legacy_fences={
            "another": True, "leases": [str(UUID(int=1))], "publication_gaps": [],
        })
        self.cmd("next", code=2)
        self.assertEqual(self.calls, [])

    def test_selected_take_sends_prove_and_level_in_actual_query(self):
        self.authorize(legacy_fences={"another": True, "leases": [], "publication_gaps": []})
        with patch.object(desk.subprocess, "check_output", return_value=b'{"gap":null}\n200') as curl:
            self.cmd("next", "--level", "warmup", response=lambda: desk.send(*self.calls[-1]), code=1)
        argv, = curl.call_args.args
        url = urlsplit(argv[-1])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "pequalnp.com", "/desk/next"))
        self.assertEqual(parse_qs(url.query), {
            "model": ["gpt-6.2-sol"], "handle": [desk.HANDLE], "kind": ["prove"],
            "level": ["warmup"], "another": ["1"],
        })

    def test_explicit_disarm_survives_scheduler_restart(self):
        self.cmd("arm")
        self.cmd("disarm")
        self.run_schedule(jumps=[], requests=[], arm=False)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.status()["intake_armed"])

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

    def seed_legacy_named(self, gap, *, request=None, captured=None):
        review = json.dumps({"desk_version": "d" * 64, "note": 17, "premise": "First check.",
                             "proof_pin": "e" * 40})
        with desk.writer(self.work) as db, db:
            db.execute("""CREATE TABLE named_intent (
                id INTEGER PRIMARY KEY, gap TEXT NOT NULL, queued_at REAL NOT NULL, review TEXT NOT NULL,
                request TEXT UNIQUE REFERENCES request(id), skipped TEXT,
                granted_lease TEXT UNIQUE REFERENCES lease(id),
                CHECK(request IS NULL OR skipped IS NULL),
                CHECK(granted_lease IS NULL OR request IS NOT NULL))""")
            if request is not None:
                received, status, body = ((self.now, captured.status, captured.body) if captured else (None, None, None))
                db.execute("""INSERT INTO request(id,action,gap,sent,floor,received,status,body)
                    VALUES (?,'next',?,?,?,?,?,?)""", (request, gap, self.now, self.now, received, status, body))
                db.execute("INSERT INTO request_intake VALUES (?,'named')", (request,))
            db.execute("INSERT INTO named_intent(gap,queued_at,review,request) VALUES (?,?,?,?)",
                       (gap, self.now, review, request))
        return review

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

    def test_armed_restart_checks_upstream_before_first_intake_outside_desk_lock(self):
        self.cmd("arm")
        stopped = desk.upstream.Accepted("e" * 40, True)
        refreshed = []

        def refresh(work):
            with desk.writer(work) as db:
                self.assertEqual(list(db.execute("SELECT id FROM request")), [])
            refreshed.append(work)
            return stopped

        def submit(fn, *args):
            future = Future()
            future.set_result(fn(*args))
            return future

        with (patch.object(desk.upstream, "available", return_value=True),
              patch.object(desk.upstream, "refresh", side_effect=refresh),
              patch.object(desk.ThreadPoolExecutor, "submit", side_effect=submit)):
            log = self.run_schedule(jumps=[], requests=[])
        self.assertEqual(refreshed, [self.work])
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

        self.run_schedule(jumps=[], requests=[])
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
        self.assertEqual(self.cmd("next", response=reply({}, status=429, retry="900"), code=1), "rate_limited")
        self.assert_timing(self.now + 5, self.now + 15)
        self.advance()
        self.assertEqual(self.cmd("next", response=reply({"retry_after_s": 600}, status=429, retry="1"),
                                  code=1), "rate_limited")
        self.assert_timing(self.now + 600, self.now + 600)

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

    def test_schedule_ignores_unsent_legacy_nomination_without_mutating_history(self):
        start = self.now
        gap = "L-meta-7"
        review = self.seed_legacy_named(gap)
        plain, empty = {"handle": desk.HANDLE}, reply({"gap": None})
        self.run_schedule(ordinary_only=False, jumps=[start + 15, start + 30], requests=[
            (start, "next", plain, empty),
            (start + 15, "next", plain | {"hard": "1"}, empty),
            (start + 30, "next", plain, empty),
        ])
        with desk.writer(self.work) as db:
            row, = db.execute("SELECT gap,queued_at,review,request,skipped,granted_lease FROM named_intent").fetchall()
            self.assertEqual(tuple(row), (gap, start, review, None, None, None))
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT i.mode,r.gap FROM request_intake i JOIN request r ON r.id=i.request ORDER BY r.rowid"
            )], [("ordinary", None), ("hard", None), ("ordinary", None)])

    def test_legacy_unanswered_named_request_requires_exact_recovery_not_quarantine(self):
        self.cmd("arm")
        rid, gap = "7" * 24, "L-meta-7"
        review = self.seed_legacy_named(gap, request=rid)
        self.now += desk.REQUEST_TIMEOUT
        state = self.status()
        item, = state["pending"]
        self.assertEqual((item["id"], item["action"], item["gap"]), (rid, "next", gap))
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("quarantine-next", rid, code=2)
        self.assertFalse(self.status().get("quarantined_intake"))
        self.run_schedule(jumps=[self.now + 15], requests=[])
        self.cmd("next", code=2)
        self.assertEqual(self.calls, [])
        answer = receipt(7)
        self.cmd("recover", rid, "--evidence", self.evidence(item, status=200, body=answer))
        self.assertEqual(self.status()["undispatched"], [gap])
        self.assertEqual(self.status()["pending"], [])
        with desk.writer(self.work) as db:
            row, = db.execute("SELECT review,request,granted_lease FROM named_intent").fetchall()
            self.assertEqual(tuple(row), (review, rid, answer["lease"]["id"]))

    def test_wrong_legacy_named_grant_stays_captured_and_requires_exact_inactivity(self):
        self.cmd("arm")
        rid, gap = "4" * 24, "L-meta-4"
        wrong = receipt(5)
        wrong_gap, wrong_token = wrong["gap"]["id"], wrong["lease"]["id"]
        captured = reply(wrong)
        self.seed_legacy_named(gap, request=rid, captured=captured)
        self.now += desk.REQUEST_TIMEOUT
        self.run_schedule(jumps=[], requests=[])
        state = self.status()
        self.assertEqual((state["active"], state["undispatched"]), ([], []))
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.assertNotIn(wrong_token, json.dumps(state))
        item, = state["pending"]
        self.assertEqual((item["id"], item["gap"], item["action"], item["status"]), (rid, gap, "next", 200))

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
        with desk.writer(self.work) as db:
            row = db.execute("SELECT outcome,body FROM request WHERE id=?", (rid,)).fetchone()
            self.assertEqual(tuple(row), ("inactive", captured.body))
        self.run_schedule(jumps=[], requests=[(self.now, "next", {"handle": desk.HANDLE}, reply({"gap": None}))])
        self.assertEqual(len(self.calls), 1)

    def test_paired_schedule_skips_hard_if_ordinary_fills_new_upstream_limit(self):
        for n in range(1, 4):
            self.acquire(n)
        self.advance()
        start = self.now

        def checkpoints():
            yield start + 5
            self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")
            self.cmd("disarm")
            self.cmd("release", "L-meta-4", "missing_lemma",
                     response=reply({"released": "L-meta-4", "reason": "missing_lemma"}))
            self.cmd("arm")
            yield start + 14
            yield start + 15

        ordinary = {"handle": desk.HANDLE, "another": "1"}
        self.run_schedule(
            ordinary_only=False, jumps=checkpoints(),
            requests=[(start, "next", ordinary, reply(receipt(4) | {"capacity": 4})),
                      (start + 15, "next", ordinary, reply(receipt(5)))],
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
        hard_backlog = reply({"gap": None, "retry_after_s": 600, "capacity": 311})
        standard = reply({"gap": None, "retry_after_s": 300}, retry="900")
        legacy_hard = reply({"gap": None, "retry_after_s": 300, "capacity": 0}, status=201, retry="900")
        log = self.run_schedule(
            before_arm=at_first_sleep, ordinary_only=False,
            jumps=[start + n for n in (4, 5, 58, 59, 118, 119, 178, 179, 193, 194)],
            requests=[
                (start, "release", {"lease": str(UUID(int=1)), "reason": "exhausted", "program": "a" * 64},
                 reply({"released": first, "reason": "exhausted", "retry_after_s": 600}, retry="900")),
                (start + 5, "beat", {"lease": str(UUID(int=2))},
                 reply({"lease": receipt(2)["lease"], "retry_after_s": 600})),
                (start + 59, "next", ordinary, backlog),
                (start + 119, "next", hard, hard_backlog),
                (start + 179, "next", ordinary, standard),
                (start + 194, "next", hard, legacy_hard),
            ],
        )
        self.assertIn(f"release released {first}", log)
        self.assertEqual([line for line in log.splitlines() if line.startswith("empty")],
                         ["empty (60-second poll)"] * 2 + ["empty (15-second poll)"] * 2)
        self.assertEqual([row["gap"] for row in self.status()["active"]], [second])
        self.assertEqual(self.status()["wait_seconds"], 15)
        self.assertEqual(self.status()["capacity"]["upstream_slots"], 311)

    def test_throttled_release_keeps_exact_decision_and_retries_after_its_floor(self):
        first, second = [self.acquire(n) for n in (1, 2)]
        start = self.now
        token = str(UUID(int=1))
        program = 'a' * 64
        first_params = {"lease": token, "reason": "exhausted", "program": program}
        self.cmd("queue-release", first, "exhausted", "--program", program)
        self.cmd("queue-release", second, "missing_lemma")

        self.run_schedule(arm=False, jumps=[], requests=[
            (start, "release", first_params, reply({}, status=429)),
            (start, "release", {"lease": str(UUID(int=2)), "reason": "missing_lemma"},
             reply({"released": second, "reason": "missing_lemma"})),
        ])
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual([row["gap"] for row in state["active"]], [first])
        self.assertEqual(state["queued_releases"], [{"gap": first, "reason": "exhausted"}])
        self.cmd("release", first, "exhausted", "--program", program, code=2)
        self.cmd("queue-release", first, "other", code=2)
        self.run_schedule(arm=False, jumps=[start + desk.SPACING], requests=[
            (start + desk.SPACING, "release", first_params,
             reply({"released": first, "reason": "exhausted"})),
        ])
        self.assertEqual(self.status()["active"], [])
        self.assertEqual(self.status()["queued_releases"], [])

    def test_address_throttled_release_cools_all_traffic_then_yields_to_due_work(self):
        first, second = [self.acquire(n) for n in (1, 2)]
        self.advance()
        second_lease = receipt(2)["lease"]
        self.cmd("beat", second, response=reply({"lease": second_lease}))
        self.now = start = self.now + desk.BEAT_INTERVAL
        cooldown = start + 22
        program = "a" * 64
        release = {"lease": str(UUID(int=1)), "reason": "exhausted", "program": program}
        self.cmd("queue-release", first, "exhausted", "--program", program)
        self.cmd("arm")

        def throttled():
            self.now = start + 2
            return reply({
                "error": "too many requests from this address in this minute; ask again when the minute turns (retry_after_s)",
                "retry_after_s": 20,
            }, status=429)

        self.run_schedule(jumps=[start + 5, cooldown - 1], requests=[
            (start, "release", release, throttled),
        ])
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["queued_releases"], [{"gap": first, "reason": "exhausted"}])
        self.assertEqual(state["intake"]["reconsider_at"], cooldown)
        self.assert_timing(cooldown, cooldown)
        self.cmd("release", first, "exhausted", "--program", program, code=2)
        self.cmd("release", second, "other", code=2)
        self.cmd("beat", second, code=2)
        self.cmd("next", code=2)

        self.run_schedule(jumps=[cooldown, cooldown + 4, cooldown + 5, cooldown + 9, cooldown + 10], requests=[
            (cooldown, "beat", {"lease": second_lease["id"]}, reply({"lease": second_lease})),
            (cooldown + 5, "next", {"handle": desk.HANDLE, "another": "1"}, reply({"gap": None})),
            (cooldown + 10, "release", release, reply({"released": first, "reason": "exhausted"})),
        ])
        state = self.status()
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["queued_releases"], [])
        self.assertEqual([row["gap"] for row in state["active"]], [second])

    def test_historical_settled_429_uses_original_hint_without_rewriting_request(self):
        gap = self.acquire(1)
        start = self.now
        self.cmd("queue-release", gap, "other")
        token = str(UUID(int=1))
        limited = reply({"retry_after_s": 20}, status=429)
        old_floor = start + desk.SPACING
        with desk.writer(self.work) as db, db:
            db.execute("""
                INSERT INTO request(id,action,gap,lease,reason,sent,received,floor,status,body,outcome)
                VALUES ('legacy','release',?,?,?,?,?,?,429,?,'rate_limited')
            """, (gap, token, "other", start, start, old_floor, limited.body))
        self.assert_timing(start + 20, start + 20)
        self.run_schedule(arm=False, jumps=[old_floor, start + 19], requests=[])
        self.now = start + 20
        self.cmd("release", gap, "other", response=reply({"released": gap, "reason": "other"}))
        self.assertEqual(self.status()["active"], [])
        with desk.writer(self.work) as db:
            self.assertEqual(tuple(db.execute("SELECT floor,body FROM request WHERE id='legacy'").fetchone()),
                             (old_floor, limited.body))

    def test_successful_intake_backlog_hint_does_not_delay_initial_release(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        self.cmd("next", response=reply({"gap": None, "retry_after_s": 600}), code=1)
        self.assert_timing(start + desk.SPACING, start + desk.SLOW_POLL_INTERVAL)
        self.cmd("queue-release", gap, "other")
        self.run_schedule(arm=False, jumps=[], requests=[
            (start, "release", {"lease": str(UUID(int=1)), "reason": "other"},
             reply({"released": gap, "reason": "other"})),
        ])
        self.assertEqual(self.status()["active"], [])

    def test_throttle_with_release_ack_fields_stays_fenced(self):
        gap = self.acquire(1)
        self.cmd("queue-release", gap, "missing_lemma")
        start = self.now
        self.run_schedule(arm=False, jumps=[start + desk.SPACING, start + 20], requests=[
            (start, "release", {"lease": str(UUID(int=1)), "reason": "missing_lemma"},
             reply({"released": gap, "reason": "missing_lemma", "retry_after_s": 20}, status=429)),
        ])
        state = self.status()
        self.assertEqual(state["address_retry_at"], 0)
        pending, = state["pending"]
        self.assertEqual((pending["gap"], pending["status"]), (gap, 429))
        self.assertEqual(state["intake"]["blocker"], "pending_request")
        self.cmd("release", gap, "missing_lemma", code=2)
        self.assertEqual(state["queued_releases"], [])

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
        self.assertEqual(state["intake"]["blocker"], "disarmed")
        pending, = state["pending"]
        self.assertEqual((pending["action"], pending["gap"]), ("release", gap))
        self.assertEqual(state["fenced_releases"], [pending["id"]])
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
                (start, "next", params, reply({}, status=429, retry="900")),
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
        self.run_schedule(jumps=[], requests=[])
        self.assertTrue(self.status()["intake_armed"])
        self.assertEqual(self.status()["pending"], [item])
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

    def test_schedule_fills_seven_worker_slots_with_larger_upstream_allowance(self):
        self.authorize(worker_slots=7)
        self.assertEqual(self.status()["capacity"], {
            "worker_slots": 7, "upstream_slots": None, "observed_at": None, "effective": 7,
        })
        start = self.now
        grants = [f"L-meta-{n}" for n in range(1, 8)]
        slots = [start + n * 15 for n in range(8)]
        params = {"handle": desk.HANDLE}
        log = self.run_schedule(
            # The final checkpoint is at the cleared floor for an eighth request.
            jumps=slots[1:],
            requests=[
                (slots[n - 1], "next", params | ({"another": "1"} if n > 1 else {}),
                 reply(receipt(n) if n > 1 else receipt(n) | {"capacity": 311}))
                for n in range(1, 8)
            ],
        )
        self.assertEqual([line for line in log.splitlines() if line.startswith("grant ")],
                         [f"grant {gap}" for gap in grants])
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assertEqual(state["wait_seconds"], 0)
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["capacity"], {
            "worker_slots": 7, "upstream_slots": 311, "observed_at": start, "effective": 7,
        })
        self.assertEqual(state["pending"], [])
        self.assertEqual([r["gap"] for r in state["active"]], grants)
        self.assertCountEqual(state["undispatched"], grants)

    def test_only_valid_upstream_capacity_replaces_the_previous_observation(self):
        self.cmd("arm")
        self.cmd("next", response=reply(receipt(1) | {"capacity": 311}))
        self.advance()
        self.cmd("next", response=reply({"gap": None, "capacity": 2}), code=1)
        smaller = {"worker_slots": 5, "upstream_slots": 2, "observed_at": self.now, "effective": 2}
        self.assertEqual(self.status()["capacity"], smaller)
        for value in ("1", True, False, -1):
            with self.subTest(capacity=value):
                self.advance()
                self.cmd("next", response=reply({"gap": None, "capacity": value}), code=1)
                self.assertEqual(self.status()["capacity"], smaller)
        self.advance()
        self.cmd("next", response=reply({"gap": None, "capacity": 0}), code=1)
        self.assertEqual(self.status()["capacity"], smaller | {
            "upstream_slots": 0, "observed_at": self.now, "effective": 0,
        })
        self.advance()
        self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")
        self.assertEqual([row["gap"] for row in self.status()["active"]], ["L-meta-1"])
        self.cmd("next", code=2)

    def test_missing_worker_slots_block_intake_but_not_queued_release_or_renewal(self):
        _, second = self.two_live_leases()
        self.cmd("next", response=reply({"gap": None, "capacity": 311}), code=1)
        observed = self.now
        self.now = start = second + desk.BEAT_INTERVAL
        path = self.authorize()
        data = json.loads(path.read_text())
        del data["worker_slots"]
        self.file(path.name, data)
        self.cmd("queue-release", "L-meta-1", "other")
        self.cmd("arm")

        renew_at = start + desk.SPACING
        self.run_schedule(jumps=[renew_at], requests=[
            (start, "release", {"lease": str(UUID(int=1)), "reason": "other"},
             reply({"released": "L-meta-1", "reason": "other"})),
            (renew_at, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
        ])
        state = self.status()
        self.assertEqual(state["authority"], "authorized")
        self.assertEqual(state["queued_releases"], [])
        self.assertEqual([(row["gap"], row["beat"]) for row in state["active"]], [("L-meta-2", renew_at)])
        self.assertEqual(state["intake"]["blocker"], "worker_capacity_unavailable")
        self.assertEqual(state["capacity"], {
            "worker_slots": None, "upstream_slots": 311, "observed_at": observed, "effective": None,
        })
        self.cmd("next", code=2)
        for invalid_slots in (0, True, "5"):
            with self.subTest(worker_slots=invalid_slots):
                self.authorize(worker_slots=invalid_slots)
                self.assertEqual(self.status()["intake"]["blocker"], "worker_capacity_unavailable")
                self.cmd("next", code=2)

    def test_schedule_polls_without_reserve_then_prioritizes_due_beats(self):
        first, second = self.two_live_leases()
        start = first + 260  # The former two-lease reserve would renew early here.
        self.now = start
        first_due, second_due = first + desk.BEAT_INTERVAL, second + desk.BEAT_INTERVAL
        grant_at = second_due + desk.SPACING
        params = {"handle": desk.HANDLE, "another": "1"}
        self.cmd("arm")

        def first_response():
            self.cmd("next", code=2)  # The scheduling lock still excludes manual calls.
            self.cmd("next", "--hard", code=2)
            return reply({"gap": None}, retry="40")

        log = self.run_schedule(
            jumps=[start + 15, start + 30, first_due,
                   second_due - 1, second_due, grant_at - 1, grant_at],
            requests=[
                (start, "next", params, first_response),
                (start + 15, "next", params, reply({}, status=429, retry="40")),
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
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove", "level": "solid"})])
        self.assertEqual(self.status()["intake"], {
            "blocker": "expired_lease", "reconsider_at": None, "gap": "L-meta-1",
        })

    def test_uncertain_intake_limits_refill_but_does_not_delay_renewals(self):
        first, second = self.two_live_leases()
        third = self.acquire(3)
        self.advance()
        start = self.now

        def checkpoints():
            self.cmd("queue-release", third, "other")
            yield start + 1
            yield from (first + 260, first + 275, first + 290, first + 600, second + 600, first + 800)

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

    def worker_1101_pair(self):
        self.acquire(1)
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

    def test_three_holds_and_one_uncertain_take_can_fill_exactly_one_slot(self):
        for n in range(1, 4):
            self.acquire(n)
        self.advance()
        now = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        self.run_schedule(jumps=[now + 15, now + 30], requests=[
            (now, "next", params, TimeoutError()),
            (now + 15, "next", params, reply(receipt(4))),
        ])
        state = self.status()
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["quarantined_intake"], [state["pending"][0]["id"]])
        self.assertEqual(len(state["active"]), 4)

    def test_four_holds_charge_uncertain_take_and_release_until_confirmed(self):
        for n in range(1, 5):
            self.acquire(n)
        self.advance()
        now = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        self.run_schedule(jumps=[now + 15], requests=[(now, "next", params, TimeoutError())])
        [take] = self.status()["pending"]
        self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")
        self.cmd("queue-release", "L-meta-4", "other")
        lease = str(UUID(int=4))
        self.run_schedule(jumps=[now + 30], requests=[
            (now + 15, "release", {"lease": lease, "reason": "other"}, TimeoutError()),
        ])
        state = self.status()
        self.assertEqual(state["intake"]["blocker"], "at_capacity")
        self.assertEqual(state["quarantined_intake"], [take["id"]])
        release = next(row for row in state["pending"] if row["action"] == "release")
        self.cmd("recover", release["id"], "--evidence",
                 self.evidence(release, lease=lease, status=200, body={"released": "L-meta-4", "reason": "other"}))
        self.advance()
        self.run_schedule(jumps=[], requests=[(self.now, "next", params, reply(receipt(5)))])
        self.assertEqual(self.status()["intake"]["blocker"], "at_capacity")

    def test_recovered_fifth_grant_replaces_its_unknown_take_charge(self):
        for n in range(1, 5):
            self.acquire(n)
        self.advance()
        before = len(self.calls)
        with patch.object(desk, "finish", side_effect=StopSchedule):
            with self.assertRaises(StopSchedule):
                self.cmd("next", response=reply(receipt(5)))
        status = self.status()
        [pending] = status["pending"]
        self.assertEqual(len(status["active"]), 4)
        self.cmd("recover", pending["id"])
        status = self.status()
        self.assertEqual((len(status["active"]), status["pending"]), (5, []))
        self.assertEqual(len(self.calls), before + 1)

    def test_release_timeout_and_quarantine_allow_fresh_grants_and_an_exact_reoffer(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        reoffer = receipt(2) | {"gap": receipt(1)["gap"]}
        incidents = []

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield start + 1
            incidents.extend(self.status()["pending"])
            yield start + 15
            yield start + 30
            self.assertEqual(self.status()["pending"], incidents)
            self.assertEqual([r["gap"] for r in self.status()["active"]], [gap])
            self.cmd("queue-release", gap, "missing_lemma")
            yield start + 31

        self.run_schedule(ordinary_only=False, jumps=checkpoints(), requests=[
            (start, "next", params, TimeoutError()),
            (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"}, TimeoutError()),
            (start + 15, "next", params, reply({"gap": None})),
            (start + 30, "next", params, reply(reoffer)),
            (start + 31, "release", {"lease": str(UUID(int=2)), "reason": "missing_lemma"},
             reply({"released": gap, "reason": "missing_lemma"})),
        ])
        self.assertEqual(self.status()["pending"], incidents)
        with desk.writer(self.work) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT closed FROM lease ORDER BY id")],
                             [("superseded",), ("missing_lemma",)])
        old_release = incidents[1]
        evidence = self.evidence(old_release, lease=str(UUID(int=1)), status=200,
                                 body={"released": gap, "reason": "other"})
        self.cmd("recover", old_release["id"], "--evidence", evidence)
        self.assertEqual(self.status()["pending"], incidents[:1])
        with desk.writer(self.work) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT closed FROM lease ORDER BY id")],
                             [("other",), ("missing_lemma",)])

    def test_fresh_next_replans_when_renewal_becomes_due_before_send(self):
        gap, renewal = self.acquire(1), self.acquire(2)
        self.advance()
        start = self.now
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE lease SET expiry=?,beat=? WHERE gap=?",
                       (start + 16 + desk.REQUEST_TIMEOUT, start, renewal))
        params = {"handle": desk.HANDLE, "another": "1"}
        original_dispatch = desk.dispatch

        def dispatch(db, args, *rest, **kwargs):
            if getattr(args, "ordinary_only", False) and self.now == start + 15:
                self.now += 1
            return original_dispatch(db, args, *rest, **kwargs)

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield from (start + 1, start + 15, start + 21)

        with patch.object(desk, "dispatch", dispatch):
            self.run_schedule(jumps=checkpoints(), requests=[
                (start, "next", params, TimeoutError()),
                (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"},
                 desk.Reply(500, None, b"error code: 1101\n")),
                (start + 16, "beat", {"lease": str(UUID(int=2))}, reply({"lease": receipt(2)["lease"]})),
                (start + 21, "next", params, reply(receipt(3))),
            ])
        self.assertIn("L-meta-3", self.status()["undispatched"])

    def test_fresh_intake_preserves_an_unrecognized_release_response(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now

        def checkpoints():
            self.cmd("queue-release", gap, "other")
            yield from (start + 1, start + 15, start + 30)

        self.run_schedule(jumps=checkpoints(), requests=[
            (start, "next", {"handle": desk.HANDLE, "another": "1"}, TimeoutError()),
            (start + 1, "release", {"lease": str(UUID(int=1)), "reason": "other"},
             desk.Reply(500, None, b"unrecognized failure")),
        ])
        state = self.status()
        self.assertEqual([(r["action"], r["status"]) for r in state["pending"]],
                         [("next", None), ("release", 500)])
        self.assertEqual(state["intake"]["blocker"], "pending_request")

    def test_fresh_next_does_not_send_when_stop_latches_after_planning(self):
        gap = self.acquire(1)
        self.advance()
        start = self.now
        params = {"handle": desk.HANDLE, "another": "1"}
        original_dispatch = desk.dispatch

        def dispatch(db, args, *rest, **kwargs):
            if getattr(args, "ordinary_only", False):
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
        self.assertEqual(len(self.status()["pending"]), 2)

    def test_each_ordinary_timeout_is_recorded_without_enabling_manual_intake(self):
        start = self.now
        params = {"handle": desk.HANDLE}
        self.run_schedule(
            ordinary_only=False, jumps=[start + 15, start + 30, start + 45],
            requests=[
                (start, "next", params, TimeoutError()),
                (start + 15, "next", params | {"another": "1"}, TimeoutError()),
                (start + 30, "next", params | {"another": "1"}, reply({"gap": None, "retry_after_s": 600})),
            ],
        )
        state = self.status()
        original, second = state["pending"]
        self.assertEqual(state["quarantined_intake"], [original["id"], second["id"]])
        self.assertEqual(state["intake"]["blocker"], "retry_floor")
        self.cmd("next", code=2)
        self.assertEqual(len(self.calls), 3)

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

    def test_captured_failed_beat_fences_the_generation_but_not_fresh_ordinary_intake(self):
        self.acquire(1)
        self.advance()
        self.cmd("beat", "L-meta-1", response=desk.Reply(500, None, b"error code: 1101\n"), code=2)
        incident, = self.status()["pending"]
        self.now += desk.SPACING
        start = self.now
        self.run_schedule(ordinary_only=False, jumps=[start + 15], requests=[
            (start, "next", {"handle": desk.HANDLE, "another": "1"}, reply(receipt(2))),
            (start + 15, "next", {"handle": desk.HANDLE, "another": "1"}, reply({"gap": None})),
        ])
        state = self.status()
        self.assertEqual(state["pending"], [incident])
        self.assertEqual(state["fenced_beats"], [incident["id"]])
        self.assertEqual([row["gap"] for row in state["active"]], ["L-meta-1", "L-meta-2"])
        self.cmd("beat", "L-meta-1", code=2)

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
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove", "level": "solid"})])

    def test_next_preserves_expired_grant_without_retrying(self):
        data = receipt(1)
        data["lease"]["expires_at"] = datetime.fromtimestamp(self.now - 1, timezone.utc).isoformat()
        self.assertEqual(self.cmd("next", response=reply(data), code=1), "grant L-meta-1")
        self.assertEqual(self.calls, [("next", {"handle": desk.HANDLE, "kind": "prove", "level": "solid"})])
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

    def test_concurrent_status_and_exact_recovery_after_worker_slots_drop(self):
        self.acquire(1)
        self.advance()
        start = self.now
        self.cmd("arm")
        response = reply(receipt(3) | {"capacity": 311}, retry="250")

        def received():
            item, = self.status()["pending"]
            self.assertEqual(item["action"], "next")
            self.cmd("next", code=2)  # lock is held across transport
            self.authorize(worker_slots=1)
            self.now += 7
            return response

        with patch("desk.finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cmd("next", response=received)
        item, = self.status()["pending"]
        self.assertEqual(self.status()["capacity"], {
            "worker_slots": 1, "upstream_slots": None, "observed_at": None, "effective": 1,
        })
        self.assert_timing(start + 12, start + 22)
        self.cmd("next", code=2)
        self.cmd("recover", item["id"])
        state = self.status()
        self.assertTrue(state["intake_armed"])
        self.assert_timing(start + 12, start + 22)
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["undispatched"], ["L-meta-1", "L-meta-3"])
        self.assertEqual(state["capacity"], {
            "worker_slots": 1, "upstream_slots": 311, "observed_at": start + 7, "effective": 1,
        })
        self.assertEqual(Path(self.cmd("receipt", "L-meta-3")).read_bytes(), response.body)
        self.cmd("recover", item["id"], code=2)
        self.assertEqual(len(self.calls), 2)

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
        quarantine, release = self.worker_1101_pair()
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
