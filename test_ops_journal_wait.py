import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


OPS = Path(__file__).resolve().parent / "ops"
SCRIPT = OPS / "ops-journal-wait.py"
JOURNALCTL = shutil.which("journalctl")
REMOTE = shutil.which("systemd-journal-remote") or (
    Path(JOURNALCTL).resolve().parent.parent / "lib/systemd/systemd-journal-remote"
    if JOURNALCTL else None
)
UNIT = "pnp-ec2-lifecycle.service"
PERFORMANCE = "pnp-gleam-leader-discussions.service"
GAP_ALERTS = "pnp-ec2-github-gap-alerts.service"
REPAIR = "pnp-ec2-repair.service"


def grant_ended(**changes):
    data = {"run": "L-ab-1-fixture", "revision": 7, "state": "released",
            "evidence": "desk release acknowledgment: other", "expiry": 1700000000.5,
            "generation": "a" * 64} | changes
    return "lifecycle grant-ended L-ab-1 " + json.dumps(data, separators=(",", ":"))


@unittest.skipUnless(JOURNALCTL and REMOTE and os.access(REMOTE, os.X_OK),
                     "real journal fixture requires journalctl and systemd-journal-remote")
class JournalWakeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Path(directory.name) / "fixture.journal"
        self.state = Path(directory.name) / "wake.json"
        self.origin = int(time.time()) * 1_000_000
        self.seq = 0
        self.since = datetime.datetime.fromtimestamp(self.origin // 1_000_000,
                                                      datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def ingest(self, records):
        rows = bytearray()
        for unit, ident, message in records:
            seq = self.seq
            self.seq += 1
            rows.extend(f"__REALTIME_TIMESTAMP={self.origin + seq}\n"
                        f"__MONOTONIC_TIMESTAMP={100000 + seq}\n"
                        f"_BOOT_ID={'1' * 32}\n_MACHINE_ID={'2' * 32}\n"
                        f"_UID={os.getuid()}\n_SYSTEMD_USER_UNIT={unit}\n"
                        f"_HOSTNAME=fixture\nSYSLOG_IDENTIFIER={ident}\n".encode())
            if message is not None:
                data = message.encode()
                # Binary export framing permits literal newline in MESSAGE.
                rows.extend(b"MESSAGE\n" + len(data).to_bytes(8, "little") + data + b"\n")
            rows.extend(b"\n")
        subprocess.run([REMOTE, "--split-mode=none", f"--output={self.journal}", "-"],
                       input=rows, capture_output=True, timeout=5, check=True)

    def argv(self, *args):
        return [sys.executable, "-B", SCRIPT, "--state", self.state, *args]

    def cli(self, *args, ok=True):
        result = subprocess.run(self.argv(*args), capture_output=True, text=True, timeout=8)
        if not ok:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def initialize(self):
        self.cli("init", "--since", self.since, "--journal-file", str(self.journal))

    def pending_messages(self, messages):
        page = self.cli("pending")
        self.assertEqual(set(page), {"cursor", "lines"})
        self.assertEqual(len(page["lines"]), len(messages))
        for line, message in zip(page["lines"], messages):
            self.assertTrue(line.endswith(message), line)
        return page

    def native_matches(self, units):
        raw = subprocess.check_output([
            JOURNALCTL, f"--file={self.journal}", "--user", "--no-pager", "--utc", "--output=short-iso",
            *(f"--user-unit={unit}" for unit in units),
        ], timeout=5)
        return subprocess.check_output(["grep", "-E", "-f", OPS / "ops-journal-alerts.ere"],
                                       input=raw, text=False, timeout=5).decode().splitlines()

    def test_restart_overlap_and_order_beyond_notification_cap(self):
        selected = [(UNIT, "fixture", f"lifecycle blocked fixture {i}") for i in range(257)]
        selected[1:1] = [(PERFORMANCE, "contains-error", "ordinary"),
                         (GAP_ALERTS, "fixture", "alert exact fixture gap reference"),
                         (UNIT, "fixture", None),
                         (UNIT, "fixture", "warmup\nrenewal at risk fixture\nfailed fixture")]
        self.ingest([(UNIT, "fixture", "routine at replay boundary"),
                     ("pnp-ec2-prefixed-wrong.service", "fixture", "error must not enter"), *selected])
        self.initialize()
        first_wake = self.cli("wait")  # Discard the wake as if its completion was lost.
        first = self.cli("pending")
        self.assertEqual(first_wake["pending"], first["cursor"])
        self.assertNotIn("lifecycle blocked", json.dumps(first_wake))
        self.assertEqual(self.cli("wait"), first_wake)  # Restart adopts, not skips or re-ingests.
        self.assertIn("not the pending page", self.cli("ack", "wrong", ok=False))
        self.assertIn("no automatic reset", self.cli("init", "--since", self.since, ok=False))
        expected = self.native_matches((UNIT,))
        self.assertTrue(any(line.startswith(" ") and "failed fixture" in line for line in expected))
        seen = []
        cursor = None
        while len(seen) < len(expected):
            wake = self.cli("wait")
            page = self.cli("pending")
            self.assertEqual(wake, {"pending": page["cursor"], "lines": len(page["lines"])})
            self.assertNotEqual(cursor, page["cursor"])
            cursor = page["cursor"]
            seen.extend(page["lines"])
            self.assertEqual(self.cli("ack", cursor), {"ack": cursor})
        self.assertEqual(seen, expected)
        self.assertNotIn("contains-error", "\n".join(seen))
        self.assertNotIn("alert exact fixture gap reference", "\n".join(seen))
        self.assertIsNone(self.cli("pending"))
        self.assertIn("not the pending page", self.cli("ack", cursor, ok=False))

    def test_acked_closeout_replays_skip_pages_without_advancing_past_feedback(self):
        replay = grant_ended()
        record = (UNIT, "fixture", replay)
        self.ingest([record])
        self.initialize()
        self.cli("ack", self.cli("wait")["pending"])
        feedback = (REPAIR, "fixture", "github feedback pending revision 8")
        repair = (REPAIR, "fixture", "repair pending revision 8")
        fault = (REPAIR, "fixture", "github feedback incomplete: tool error")
        stop = (UNIT, "fixture", "lifecycle stopped: upstream STOP")
        later = (REPAIR, "fixture", "github feedback pending revision 9")
        self.ingest([record] * 17 + [feedback, record, repair, fault, stop] +
                    [(UNIT, "fixture", "routine filler")] * 10 + [later])
        wake = self.cli("wait")
        first = self.pending_messages([item[2] for item in (feedback, repair, fault, stop)])
        self.assertEqual(wake, {"pending": first["cursor"], "lines": 4})
        self.assertEqual(self.cli("wait"), wake)
        self.cli("ack", first["cursor"])
        self.cli("wait")
        self.pending_messages([later[2]])

    def test_new_exact_closeout_lifecycles_are_not_suppressed(self):
        first = grant_ended()
        self.ingest([(UNIT, "fixture", first)])
        self.initialize()
        self.cli("ack", self.cli("wait")["pending"])
        changed = [
            grant_ended(generation="b" * 64),
            grant_ended(evidence="desk release acknowledgment: submitted"),
            grant_ended(state="lost", evidence="correlated desk HTTP 410 for original lease"),
            grant_ended(revision=8),
            grant_ended(run="L-ab-1-different-run"),
            grant_ended(expiry=1700000001.5),
        ]
        self.ingest([(UNIT, "fixture", message) for message in [first, *changed, first]])
        self.cli("wait")
        self.pending_messages(changed)

    def test_restart_before_exact_ack_retains_closeout_and_unread_page(self):
        replay = grant_ended()
        record = (UNIT, "fixture", replay)
        feedback = (REPAIR, "fixture", "github feedback pending after restart")
        self.ingest([record, record] + [(UNIT, "fixture", "routine filler")] * 14 +
                    [record, feedback])
        self.initialize()
        wake = self.cli("wait")  # Simulate a process exit before Ops sees the completion.
        pending = self.pending_messages([replay, replay])
        before_ack = self.state.read_bytes()
        self.assertNotIn("acknowledged_closeouts", json.loads(before_ack))
        self.assertIn("not the pending page", self.cli("ack", "wrong", ok=False))
        self.assertEqual(self.cli("wait"), wake)
        self.assertEqual(self.cli("pending"), pending)
        self.assertEqual(self.state.read_bytes(), before_ack)
        self.cli("ack", pending["cursor"])
        self.cli("wait")
        self.pending_messages([feedback[2]])

    def test_ack_window_evicts_only_on_ack_and_old_closeout_can_realert(self):
        old, retained, new = (grant_ended(revision=revision) for revision in (7, 8, 9))
        old_key, retained_key, new_key = (sha256(message.encode("ascii")).hexdigest()
                                           for message in (old, retained, new))
        self.ingest([(UNIT, "fixture", old), (UNIT, "fixture", retained)])
        self.initialize()
        self.cli("ack", self.cli("wait")["pending"])
        state = json.loads(self.state.read_text())
        self.assertEqual(state["acknowledged_closeouts"], [old_key, retained_key])
        # Fill the durable window without thousands of separate journal ACKs.
        window = 8192
        full = [old_key, *(f"{i:064x}" for i in range(window - 2)), retained_key]
        state["acknowledged_closeouts"] = full
        self.state.write_text(json.dumps(state))

        self.ingest([(UNIT, "fixture", new)])
        wake = self.cli("wait")
        pending = self.pending_messages([new])
        state = json.loads(self.state.read_text())
        self.assertEqual(state["acknowledged_closeouts"], full)
        self.assertEqual(state["pending_closeouts"], {"cursor": pending["cursor"], "identities": [new_key]})
        self.assertEqual(self.cli("wait"), wake)
        self.cli("ack", pending["cursor"])
        trimmed = [*full[1:], new_key]
        self.assertEqual(json.loads(self.state.read_text())["acknowledged_closeouts"], trimmed)

        self.ingest([(UNIT, "fixture", message) for message in (retained, old, new)])
        wake = self.cli("wait")
        pending = self.pending_messages([old])
        self.assertEqual(self.cli("wait"), wake)
        self.assertEqual(self.cli("pending"), pending)
        self.assertEqual(json.loads(self.state.read_text())["acknowledged_closeouts"], trimmed)
        self.cli("ack", pending["cursor"])
        self.assertEqual(json.loads(self.state.read_text())["acknowledged_closeouts"], [*trimmed[1:], old_key])

    def test_nonterminal_unknown_and_ambiguous_source_alerts_stay_visible(self):
        replay = grant_ended()
        self.ingest([(UNIT, "fixture", replay)])
        self.initialize()
        self.cli("ack", self.cli("wait")["pending"])
        alerts = [
            (UNIT, "fixture", replay),
            (REPAIR, "fixture", replay),  # Byte-identical rendering from another unit.
            (UNIT, "fixture", "routine\n" + replay),
            (UNIT, "fixture", grant_ended(state="expired",
                                         evidence="last confirmed lease expiry elapsed; not a release acknowledgment")),
            (UNIT, "fixture", grant_ended(evidence="new disposition not recognized as a closeout")),
            (UNIT, "fixture", "lifecycle terminal L-ab-1 " + '{"release":"queued"}'),
            (UNIT, "tool-error", replay),
        ]
        for _ in range(2):
            self.ingest(alerts)
            self.cli("wait")
            page = self.pending_messages([message.rsplit("\n", 1)[-1] for _, _, message in alerts])
            self.cli("ack", page["cursor"])

    def test_discussion_notifications_are_muted_but_pr_feedback_and_auth_faults_wake(self):
        github = "pnp-ec2-github-alerts.service"
        discussion = "github inbox alert #1 participating thread: https://github.com/open-goat/pequalnp-proofs/discussions/105453"
        proof = "github inbox alert #2 participating thread: https://github.com/open-goat/pequalnp-proofs/pull/143897"
        fault = "github inbox poll failed: authentication unavailable"
        self.ingest([(github, "fixture", discussion), (github, "fixture", proof),
                     (github, "fixture", fault)])
        self.initialize()
        self.cli("wait")
        lines = "\n".join(self.cli("pending")["lines"])
        self.assertNotIn(discussion, lines)
        self.assertIn(proof, lines)
        self.assertIn(fault, lines)

    def test_fatal_scheduler_state_and_service_exit_wake_without_error_keyword(self):
        desk = "pnp-ec2-desk.service"
        messages = [
            "invalid private file or state I/O failure; inspect status before acting",
            "schedule state failure: OperationalError at desk.py:main:1600; code=5",
            "pnp-ec2-desk.service: Main process exited, code=exited, status=2/INVALIDARGUMENT",
        ]
        self.ingest([(desk, "fixture", message) for message in messages] +
                    [(PERFORMANCE, "fixture", "invalid private file or state I/O failure; unrelated research"),
                     (desk, "fixture", "routine scheduler ready")])
        self.initialize()
        notice = self.cli("wait")
        pending = self.cli("pending")
        self.assertEqual(len(pending["lines"]), len(messages))
        for line, message in zip(pending["lines"], messages):
            self.assertTrue(line.endswith(message), line)
        self.assertEqual(notice["pending"], pending["cursor"])
        self.cli("ack", pending["cursor"])
        self.assertIsNone(self.cli("pending"))

    def test_idle_wait_exclusive_then_real_append(self):
        self.ingest([(UNIT, "fixture", "routine before idle")])
        self.initialize()
        with subprocess.Popen(self.argv("wait"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as proc:
            try:
                # Observe the durable nonmatching checkpoint before adding the alert.
                limit = time.monotonic() + 5
                while json.loads(self.state.read_text())["cursor"] is None:
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), limit)
                    time.sleep(.01)
                with self.state.with_suffix(".json.lock").open() as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn("active waiter", self.cli("wait", ok=False))
                self.assertIsNone(self.cli("pending"))
                self.ingest([(UNIT, "fixture", "error real idle append")])
                stdout, stderr = proc.communicate(timeout=6)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout)["lines"], 1)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(3)
        self.assertIn("error real idle append", self.cli("pending")["lines"][0])

    def test_replaced_journal_does_not_seek_past_vacuumed_cursor(self):
        self.ingest([(UNIT, "fixture", "error acknowledged")])
        self.initialize()
        first = self.cli("wait")
        self.cli("ack", first["pending"])
        saved = self.state.read_bytes()
        self.journal.rename(self.journal.with_suffix(".old"))
        self.ingest([(UNIT, "fixture", "error after journal loss")])
        self.assertIn("saved journal cursor not found", self.cli("wait", ok=False))
        self.assertEqual(self.state.read_bytes(), saved)
        self.journal.unlink()
        self.assertIn("journalctl failed", self.cli("wait", ok=False))
        self.assertEqual(self.state.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
