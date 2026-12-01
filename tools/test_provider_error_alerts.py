"""Exercise the native watcher against disposable, synthetic SQLite bindings."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase

from provider_error_alerts import PENDING_PAGE, TOOL_CODES, scan_tools


WATCHER = Path(__file__).with_name('ops-alerts.py').resolve()
KIND = 'native_provider_diagnostic_v1'
PREFIX = 'ops alert provider-error '
TOOL_KIND = 'native_tool_diagnostic_v1'
TOOL_PREFIX = 'ops alert tool-diagnostic '
CHECKER_CODE = 'checker_infrastructure_fault'
CHECKER_PREFIX = 'ops alert checker-fault '
LEASE = 'synthetic-provider-fixture-grant'
GAP = 'L-provider-fixture'
AGENT = 82739
ATTEMPT = 47198
PROMPT = 'synthetic private prompt and provider prose marker'
FINGERPRINT = 'a' * 64
ROUTER_ID = '2' * 32
GENERATION_ID = '1' * 32


def sql(path, statement, *params):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement, params)


class ProviderErrorAlerts(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.owner_dir, router, self.generation, self.stop = (
            root / name for name in ('owner', 'router', 'generation', 'stop')
        )
        for directory in (self.owner_dir, router, self.generation, self.stop):
            directory.mkdir()
        self.owner = self.owner_dir / 'intake.sqlite3'
        self.registry = router / 'handoff.sqlite3'
        self.runtime = self.generation / 'runtime.sqlite3'
        self.state = root / 'alerts.sqlite3'
        self.marker = self.generation / 'managed-generation'
        self.marker_contents = json.dumps(dict(version='managed-v1', generation='g1', identity=GENERATION_ID,
                                               router=str(router), router_identity=ROUTER_ID))
        self.marker.write_text(self.marker_contents)
        (router / 'handoff-owner').write_text(ROUTER_ID)
        self.stamp = self.stop / 'checked-at'
        self.stamp.touch()
        self.now = time.time_ns() // 1_000_000
        schemas = {
            self.owner: '''CREATE TABLE intake_control(singleton,version,armed,stopped);
                INSERT INTO intake_control VALUES (1,1,1,0);
                CREATE TABLE intake_attempts(id,kind,lease,received,reply_status,outcome,sent);
                CREATE TABLE intake_leases(lease,gap,take_attempt,admitted,issued_at,expires_at,
                                           release_reason,terminal,halted,closed);
                CREATE TABLE intake_publication(lease,gap,phase,digest,pin,pr_number,commit_sha);''',
            self.registry: '''PRAGMA application_id=1347309640;
                PRAGMA user_version=1;
                CREATE TABLE handoff_registry(singleton,identity);
                CREATE TABLE handoff_generations(generation,state,identity);
                CREATE TABLE handoff_grants(grant,generation,admission_sha256);''',
            self.runtime: '''PRAGMA journal_mode=WAL;
                CREATE TABLE scopes(id TEXT PRIMARY KEY,kind,phase,module);
                CREATE TABLE admission_receipts(grant_id TEXT PRIMARY KEY,fingerprint,response);
                CREATE TABLE scope_inputs(scope TEXT PRIMARY KEY,pin);
                CREATE TABLE agents(id INTEGER PRIMARY KEY,scope,role,parent,phase,lane,prompt);
                CREATE TABLE attempts(id INTEGER PRIMARY KEY,agent,lane,started,phase,ended);
                CREATE TABLE events(seq INTEGER PRIMARY KEY,scope,agent,at,kind,detail,attempt);
                CREATE INDEX timeline ON events(scope,seq);
                CREATE INDEX attempt_events ON events(attempt,kind) WHERE attempt>0;
                CREATE TABLE candidates(scope,digest,attempt,state);''',
        }
        for path, schema in schemas.items():
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(schema)
        sql(self.registry, 'INSERT INTO handoff_registry VALUES (1,?)', ROUTER_ID)
        sql(self.registry, "INSERT INTO handoff_generations VALUES ('g1',?,?)", str(self.generation), GENERATION_ID)
        self.scope = self.admit(LEASE, GAP, 1, AGENT)

    def admit(self, lease, gap, take, agent):
        scope = 'lease-' + sha256(lease.encode()).hexdigest()
        issued, expires = self.now - 10_000, self.now + 900_000
        outcome = json.dumps(['taken', lease, gap, issued, expires])
        sql(self.owner, "INSERT INTO intake_attempts VALUES (?,'take',NULL,?,200,?,?)", take, issued, outcome, issued)
        sql(self.owner, 'INSERT INTO intake_leases VALUES (?,?,?,1,?,?,NULL,0,0,0)', lease, gap, take, issued, expires)
        sql(self.registry, "INSERT INTO handoff_grants VALUES (?,'g1',?)", scope, FINGERPRINT)
        sql(self.runtime, "INSERT INTO scopes VALUES (?,'grant','open',?)", scope, 'PEqualNP.Outside.' + gap.replace('-', '_'))
        sql(self.runtime, 'INSERT INTO admission_receipts VALUES (?,?,?)', scope, FINGERPRINT,
            json.dumps(dict(ok=True, data=agent)))
        sql(self.runtime, 'INSERT INTO scope_inputs VALUES (?,?)', scope, 'f' * 40)
        sql(self.runtime, "INSERT INTO agents VALUES (?,?,'lead',0,'ready','model',?)", agent, scope, PROMPT)
        return scope

    def event(self, at, kind, detail, attempt=ATTEMPT, agent=AGENT, scope=None):
        sql(self.runtime, 'INSERT INTO events VALUES (NULL,?,?,?,?,?,?)',
            self.scope if scope is None else scope, agent, at, kind, detail, attempt)

    def start_attempt(self, attempt=ATTEMPT, agent=AGENT, scope=None, lane='model'):
        started = self.now - 3_000
        sql(self.runtime, "INSERT INTO attempts VALUES (?,?,?,?,'running',NULL)", attempt, agent, lane, started)
        self.event(started, 'started', lane, attempt, agent, scope)

    def commit_attempt(self, code='transport', *, attempt=ATTEMPT, agent=AGENT, scope=None,
                       lane='model', kind=KIND):
        self.start_attempt(attempt, agent, scope, lane)
        with closing(sqlite3.connect(self.runtime)) as db, db:
            self.finish_attempt(db, code, attempt, agent, self.scope if scope is None else scope, kind)

    def finish_attempt(self, db, code, attempt, agent, scope, kind=KIND):
        ended = self.now - 2_000
        db.execute("UPDATE attempts SET phase='finished',ended=? WHERE id=?", (ended, attempt))
        db.executemany('INSERT INTO events VALUES (NULL,?,?,?,?,?,?)', [
            (scope, agent, ended, 'finished', PROMPT, attempt),
            (scope, agent, ended if kind == TOOL_KIND else ended + 1, kind, code, attempt),
        ])

    def watch(self, *, opt_in=True, tool_opt_in=False, healthy=True):
        command = [sys.executable, str(WATCHER), 'native', str(self.owner_dir), str(self.stop),
                   '--registry', str(self.registry), '--alert-state', str(self.state), '--once']
        if opt_in:
            command.append('--provider-errors')
        if tool_opt_in:
            command.append('--tool-diagnostics')
        result = subprocess.run(command, text=True, capture_output=True, timeout=10)
        if healthy:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            # A fail-closed check may surface its own unhealthy status, but never a traceback/usage error.
            self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.startswith((PREFIX, TOOL_PREFIX, CHECKER_PREFIX))]
        for line in lines:
            for private in (LEASE, GAP, self.scope, str(AGENT), str(ATTEMPT),
                            PROMPT, FINGERPRINT, GENERATION_ID, ROUTER_ID, str(self.generation)):
                self.assertNotIn(private, line)
        return lines

    def test_cli_opt_in_exact_code_restart_and_higher_sequence(self):
        self.commit_attempt()
        self.assertEqual(self.watch(opt_in=False), [])
        self.assertEqual(self.watch(), [PREFIX + 'transport'])
        self.assertEqual(self.watch(), [])  # Fresh process, same durable event sequence.
        self.commit_attempt('quota', attempt=ATTEMPT + 1)
        self.assertEqual(self.watch(), [PREFIX + 'quota'])
        self.assertEqual(self.watch(), [])

    def test_abi15_schema_diagnostics_are_exact_and_restart_safe(self):
        for i, code in enumerate(('action_schema_rejected', 'action_schema_unsupported',
                                  'action_schema_rejected fixture detail', 'ACTION_SCHEMA_UNSUPPORTED')):
            self.commit_attempt(code, attempt=ATTEMPT + i)
        self.assertEqual(self.watch(), [PREFIX + 'action_schema_rejected', PREFIX + 'action_schema_unsupported'])
        self.assertEqual(self.watch(), [])

    def test_backlog_does_not_flood_or_skip_unemitted_diagnostics(self):
        for i, code in enumerate(('transport', 'quota', 'stream_incomplete')):
            self.commit_attempt(code, attempt=ATTEMPT + i)
        self.assertEqual(self.watch(), [PREFIX + 'transport', PREFIX + 'quota'])
        self.assertEqual(self.watch(), [PREFIX + 'stream_incomplete'])
        self.assertEqual(self.watch(), [])

    def test_invalid_version_code_agent_attempt_and_non_model_do_not_emit(self):
        self.commit_attempt()
        self.assertEqual(self.watch(), [PREFIX + 'transport'])
        ended = self.now - 1_000
        other = AGENT + 1
        sql(self.runtime, "INSERT INTO agents VALUES (?,?,'scout',?,'ready','model',?)", other, self.scope, AGENT, PROMPT)
        for label, kind, detail, attempt, agent in (
            ('wrong version', 'native_provider_diagnostic_v2', 'quota', ATTEMPT, AGENT),
            ('wrong kind', 'failed', 'quota', ATTEMPT, AGENT),
            ('generic prose', 'failed', 'provider quota: ' + PROMPT, ATTEMPT, AGENT),
            ('unknown code', KIND, PROMPT, ATTEMPT, AGENT),
            ('nonexact code', KIND, 'quota ', ATTEMPT, AGENT),
            ('missing attempt', KIND, 'quota', ATTEMPT + 9, AGENT),
            ('wrong agent', KIND, 'quota', ATTEMPT, other),
        ):
            with self.subTest(label=label):
                self.event(ended, kind, detail, attempt, agent)
                self.assertEqual(self.watch(), [])
        verification = ATTEMPT + 1
        self.start_attempt(verification, lane='verify')
        with closing(sqlite3.connect(self.runtime)) as db, db:
            self.finish_attempt(db, 'quota', verification, AGENT, self.scope)
        self.assertEqual(self.watch(), [])

    def test_running_and_uncommitted_attempts_do_not_emit(self):
        self.start_attempt()
        self.event(self.now - 2_500, KIND, 'quota')  # Never a committed model finish.
        self.assertEqual(self.watch(), [])
        with closing(sqlite3.connect(self.runtime)) as db, db:
            db.execute('DELETE FROM events WHERE kind=?', (KIND,))
            self.finish_attempt(db, 'timeout', ATTEMPT, AGENT, self.scope)
            self.assertEqual(self.watch(), [])  # A separate process cannot see the uncommitted transaction.
        self.assertEqual(self.watch(), [PREFIX + 'timeout'])

    def test_stop_gate_does_not_consume_pending_sequence(self):
        self.commit_attempt()
        self.stamp.unlink()
        self.assertEqual(self.watch(healthy=False), [])
        self.stamp.touch()
        stop_marker = self.stop / 'STOP'
        stop_marker.touch()
        self.assertEqual(self.watch(healthy=False), [])
        stop_marker.unlink()
        sql(self.owner, 'UPDATE intake_control SET stopped=1')
        self.assertEqual(self.watch(healthy=False), [])
        sql(self.owner, 'UPDATE intake_control SET stopped=0')
        self.assertEqual(self.watch(), [PREFIX + 'transport'])

    def test_inactive_scopes_are_not_replayed(self):
        self.commit_attempt()
        for column, value, restore in (('admitted', 0, 1), ('closed', 1, 0), ('halted', 1, 0),
                                       ('terminal', 1, 0), ('expires_at', self.now - 1, self.now + 900_000)):
            with self.subTest(column=column):
                sql(self.owner, f'UPDATE intake_leases SET {column}=?', value)
                self.assertEqual(self.watch(healthy=False), [])
                sql(self.owner, f'UPDATE intake_leases SET {column}=?', restore)
        sql(self.runtime, "UPDATE scopes SET phase='closed'")
        self.assertEqual(self.watch(healthy=False), [])

    def test_exact_marker_and_receipt_required(self):
        self.commit_attempt()
        self.marker.write_text(self.marker_contents.replace(GENERATION_ID, '3' * 32))
        self.assertEqual(self.watch(healthy=False), [])
        self.marker.write_text(self.marker_contents)
        sql(self.runtime, 'UPDATE admission_receipts SET fingerprint=?', 'b' * 64)
        self.assertEqual(self.watch(healthy=False), [])
        sql(self.runtime, 'UPDATE admission_receipts SET fingerprint=?', FINGERPRINT)
        self.assertEqual(self.watch(), [PREFIX + 'transport'])

    def test_replaced_store_cannot_silently_rebase_cursor(self):
        self.commit_attempt()
        self.assertEqual(self.watch(), [PREFIX + 'transport'])
        self.commit_attempt('quota', attempt=ATTEMPT + 1)
        original = self.runtime.with_suffix('.original')
        self.runtime.rename(original)
        with closing(sqlite3.connect(original)) as source, closing(sqlite3.connect(self.runtime)) as replacement:
            source.backup(replacement)
        sql(self.registry, 'DELETE FROM handoff_grants WHERE grant=?', self.scope)
        self.assertEqual(self.watch(healthy=False), [])
        sql(self.registry, "INSERT INTO handoff_grants VALUES (?,'g1',?)", self.scope, FINGERPRINT)
        self.assertEqual(self.watch(healthy=False), [])
        self.runtime.unlink()
        original.rename(self.runtime)
        self.assertEqual(self.watch(), [PREFIX + 'quota'])

    def test_new_scope_on_same_store_has_its_own_boundary(self):
        self.commit_attempt()
        self.assertEqual(self.watch(), [PREFIX + 'transport'])
        sql(self.owner, 'UPDATE intake_leases SET closed=1')
        agent = AGENT + 1
        scope = self.admit('another-synthetic-grant', 'L-new-synthetic-proof', 2, agent)
        self.commit_attempt('stream_incomplete', attempt=ATTEMPT + 1, agent=agent, scope=scope)
        self.assertEqual(self.watch(), [PREFIX + 'stream_incomplete'])
        self.assertEqual(self.watch(), [])

    def test_tool_lane_coalesces_exact_codes_per_scope_across_processes(self):
        self.commit_attempt('deadline', lane='cheap', kind=TOOL_KIND)
        self.commit_attempt('deadline', attempt=ATTEMPT + 1, lane='diagnostic', kind=TOOL_KIND)
        self.commit_attempt('output_limit', attempt=ATTEMPT + 2, lane='solver', kind=TOOL_KIND)
        self.commit_attempt('runtime_refused', attempt=ATTEMPT + 3, lane='build', kind=TOOL_KIND)
        self.assertEqual(self.watch(), [])  # Provider opt-in does not enable tool diagnostics.
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline', TOOL_PREFIX + 'output_limit'])
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'runtime_refused'])
        self.commit_attempt('deadline', attempt=ATTEMPT + 4, lane='build', kind=TOOL_KIND)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        other = AGENT + 1
        scope = self.admit('another-tool-fixture-grant', 'L-other-tool-fixture', 2, other)
        self.commit_attempt('deadline', attempt=ATTEMPT + 5, agent=other, scope=scope,
                            lane='diagnostic', kind=TOOL_KIND)
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        self.assertEqual(self.watch(tool_opt_in=True), [])

    def test_tool_diagnostics_require_exact_kind_code_scope_and_finished_attempt(self):
        ended = self.now - 2_000
        self.commit_attempt('deadline ', lane='cheap', kind=TOOL_KIND)
        other = AGENT + 1
        scope = self.admit('another-tool-fixture-grant', 'L-other-tool-fixture', 2, other)
        for at, kind, code, attempt, agent, event_scope in (
            (ended, 'native_tool_diagnostic_v2', 'deadline', ATTEMPT, AGENT, self.scope),
            (ended, 'failed', 'deadline', ATTEMPT, AGENT, self.scope),
            (ended, TOOL_KIND, 'DEADLINE', ATTEMPT, AGENT, self.scope),
            (ended, TOOL_KIND, 'runtime_refused ' + PROMPT, ATTEMPT, AGENT, self.scope),
            (ended, TOOL_KIND, 'deadline', ATTEMPT + 99, AGENT, self.scope),
            (ended, TOOL_KIND, 'deadline', ATTEMPT, other, self.scope),
            (ended, TOOL_KIND, 'deadline', ATTEMPT, AGENT, scope),
            (ended - 1, TOOL_KIND, 'deadline', ATTEMPT, AGENT, self.scope),
        ):
            self.event(at, kind, code, attempt, agent, event_scope)
        for i, lane in enumerate(('model', 'verify', 'discussion', 'Cheap'), 1):
            self.commit_attempt('deadline', attempt=ATTEMPT + i, lane=lane, kind=TOOL_KIND)
        running = ATTEMPT + 5
        self.start_attempt(running, lane='cheap')
        self.event(ended, TOOL_KIND, 'runtime_refused', running)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        with closing(sqlite3.connect(self.runtime)) as db, db:
            db.execute('DELETE FROM events WHERE kind=? AND attempt=?', (TOOL_KIND, running))
            self.finish_attempt(db, 'output_limit', running, AGENT, self.scope, TOOL_KIND)
            self.assertEqual(self.watch(tool_opt_in=True), [])
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'output_limit'])

    def test_checker_fault_requires_exact_finished_verify_result(self):
        ended = self.now - 2_000
        other = AGENT + 1
        other_scope = self.admit('other-checker-grant', 'L-other-checker', 2, other)
        fault = 'infrastructure_fault'
        for i, (lane, phase, end, detail) in enumerate((
            ('verify', 'finished', ended, 'rejected'),
            ('build', 'finished', ended, fault),
            ('Verify', 'finished', ended, fault),
            ('verify', 'running', None, fault),
            ('verify', 'finished', 0, fault),
            ('verify', 'finished', ended, 'INFRASTRUCTURE_FAULT'),
            ('verify', 'finished', ended, fault + ' ' + PROMPT),
            ('verify', 'finished', ended, fault),
        )):
            attempt, agent = ATTEMPT + i, other if i == 7 else AGENT
            sql(self.runtime, 'INSERT INTO attempts VALUES (?,?,?,?,?,?)',
                attempt, agent, lane, ended - 1, phase, end)
            self.event(ended + 1, 'finished', detail, attempt)
        valid = ATTEMPT + 8
        self.start_attempt(valid, lane='verify')
        sql(self.runtime, "UPDATE attempts SET phase='finished',ended=? WHERE id=?", ended, valid)
        self.event(ended, 'candidate_infrastructure_fault', 'd' * 64, attempt=0)
        self.event(ended, 'finished', fault, attempt=0)
        self.event(ended, 'FINISHED', fault, attempt=valid)
        self.event(ended, TOOL_KIND, CHECKER_CODE, attempt=valid)
        self.event(ended, 'finished', fault, attempt=valid, scope=other_scope)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        self.assertEqual(self.pending_command('tool-pending'), [])
        # The producer samples the finish event timestamp separately from ended.
        self.event(ended + 1, 'finished', fault, attempt=valid)
        self.assertEqual(self.watch(), [])
        self.assertEqual(self.watch(tool_opt_in=True), [CHECKER_PREFIX + CHECKER_CODE])
        self.assertEqual(self.watch(tool_opt_in=True), [])

    def test_checker_fault_repeats_with_distinct_ids_and_survives_lost_stdout(self):
        self.commit_attempt('deadline', lane='cheap', kind=TOOL_KIND)
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        for attempt in range(ATTEMPT + 1, ATTEMPT + 4):
            self.start_attempt(attempt, lane='verify')
            ended = self.now - 2_000
            sql(self.runtime, "UPDATE attempts SET phase='finished',ended=? WHERE id=?", ended, attempt)
            self.event(ended, 'finished', 'infrastructure_fault', attempt=attempt)
        # Discard the first scan's stdout-equivalent list; pending was committed.
        self.assertEqual(scan_tools(self.owner, self.registry, self.state, self.now, lambda: True),
                         ([CHECKER_CODE] * 2, False))
        self.assertEqual(self.watch(tool_opt_in=True), [CHECKER_PREFIX + CHECKER_CODE])
        self.assertEqual(self.watch(tool_opt_in=True), [])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute('SELECT seen FROM tool_diagnostic_cursor').fetchall(), [(1,)])
        (self.stop / 'STOP').touch()
        sql(self.owner, 'UPDATE intake_leases SET terminal=1 WHERE lease=?', LEASE)
        rows = self.pending_command('tool-pending')
        self.assertEqual([row['code'] for row in rows], ['deadline', *([CHECKER_CODE] * 3)])
        self.assertEqual(len({row['id'] for row in rows}), 4)
        for row in rows:
            self.assertEqual(set(row), {'id', 'code'})
            self.assertRegex(row['id'], r'^[a-f0-9]{64}$')
        self.assertEqual(self.pending_command('tool-ack', rows[2]['id']), {'removed': 1})
        self.assertEqual(self.pending_command('tool-pending'), [*rows[:2], rows[3]])

    def test_checker_fault_does_not_rewind_existing_tool_cursor(self):
        self.start_attempt(lane='verify')
        ended = self.now - 2_000
        sql(self.runtime, "UPDATE attempts SET phase='finished',ended=? WHERE id=?", ended, ATTEMPT)
        # Seed an existing cursor as written by the previous tool-only reader.
        # Start with its real binding from the initial scan at seq 1.
        self.assertEqual(self.watch(tool_opt_in=True), [])
        sql(self.runtime, "INSERT INTO events VALUES (1352,?,?,?,'finished','infrastructure_fault',?)",
            self.scope, AGENT, ended, ATTEMPT)
        anchor = sha256(json.dumps((1352, AGENT, ended, ATTEMPT)).encode()).hexdigest()
        sql(self.state, 'UPDATE tool_diagnostic_cursor SET seq=1352,anchor=?', anchor)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        self.assertEqual(self.pending_command('tool-pending'), [])

    def test_tool_alert_state_rejects_source_aliases(self):
        for source in (self.owner, self.registry, self.runtime):
            with self.subTest(source=source.name):
                self.state.symlink_to(source)
                with self.assertRaisesRegex(ValueError, 'alert state is a source database'):
                    scan_tools(self.owner, self.registry, self.state, self.now, lambda: True)
                for args in (('tool-pending',), ('tool-ack', 'a' * 64)):
                    result = subprocess.run([sys.executable, str(WATCHER), args[0], str(self.state), *args[1:]],
                                            text=True, capture_output=True, timeout=8)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn('attachment failed', result.stdout)
                self.state.unlink()

    def test_tool_scan_honors_stop_and_does_not_advance_provider_cursor(self):
        self.commit_attempt()
        for _ in range(64):
            self.event(self.now - 2_000, 'noise', PROMPT)
        self.commit_attempt('deadline', attempt=ATTEMPT + 1, lane='cheap', kind=TOOL_KIND)
        marker = self.stop / 'STOP'
        marker.touch()
        self.assertEqual(self.watch(opt_in=False, tool_opt_in=True, healthy=False), [])
        marker.unlink()
        self.assertEqual(self.watch(opt_in=False, tool_opt_in=True), [])  # First bounded page.
        self.assertEqual(self.watch(opt_in=False, tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        self.assertEqual(self.watch(tool_opt_in=True), [PREFIX + 'transport'])
        self.assertEqual(self.watch(tool_opt_in=True), [])

    def test_tool_scan_preserves_progress_when_another_admission_is_unbound(self):
        self.commit_attempt('deadline', lane='build', kind=TOOL_KIND)
        other = AGENT + 1
        scope = self.admit('another-tool-fixture-grant', 'L-other-tool-fixture', 2, other)
        self.commit_attempt('deadline', attempt=ATTEMPT + 1, agent=other, scope=scope,
                            lane='solver', kind=TOOL_KIND)
        sql(self.runtime, 'UPDATE admission_receipts SET fingerprint=? WHERE grant_id=?', 'b' * 64, scope)
        self.assertEqual(self.watch(tool_opt_in=True, healthy=False), [TOOL_PREFIX + 'deadline'])
        sql(self.runtime, 'UPDATE admission_receipts SET fingerprint=? WHERE grant_id=?', FINGERPRINT, scope)
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        self.assertEqual(self.watch(tool_opt_in=True), [])

    def test_tool_dedup_retains_expired_renewable_scope_and_prunes_terminal_scope(self):
        self.commit_attempt('deadline', lane='cheap', kind=TOOL_KIND)
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        sql(self.owner, 'UPDATE intake_leases SET expires_at=? WHERE lease=?', self.now - 1, LEASE)
        other = AGENT + 1
        scope = self.admit('another-tool-fixture-grant', 'L-other-tool-fixture', 2, other)
        self.commit_attempt('deadline', attempt=ATTEMPT + 1, agent=other, scope=scope,
                            lane='cheap', kind=TOOL_KIND)
        self.assertEqual(self.watch(tool_opt_in=True), [TOOL_PREFIX + 'deadline'])
        sql(self.owner, 'UPDATE intake_leases SET expires_at=? WHERE lease=?', self.now + 900_000, LEASE)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        sql(self.owner, 'UPDATE intake_leases SET terminal=1 WHERE lease=?', LEASE)
        self.assertEqual(self.watch(tool_opt_in=True), [])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute('SELECT scope FROM tool_diagnostic_cursor').fetchall(), [(scope,)])

    def pending_command(self, command, *ids):
        done = subprocess.run([sys.executable, str(WATCHER), command, str(self.state), *ids],
                              text=True, capture_output=True, timeout=8, check=True)
        return json.loads(done.stdout)

    def test_tool_pending_commits_with_cursor_and_survives_lost_stdout_and_stop(self):
        self.commit_attempt('deadline', lane='cheap', kind=TOOL_KIND)
        safety = iter([True, False])
        self.assertEqual(scan_tools(self.owner, self.registry, self.state, self.now,
                                    safety.__next__), ([], False))
        self.assertEqual(self.pending_command('tool-pending'), [])
        scan_tools(self.owner, self.registry, self.state, self.now, lambda: True)
        # Simulate losing the result before the first console write.
        self.assertEqual(self.watch(tool_opt_in=True), [])
        [record] = self.pending_command('tool-pending')
        self.assertEqual(set(record), {'id', 'code'})
        self.assertRegex(record['id'], r'^[a-f0-9]{64}$')
        self.assertEqual(record['code'], 'deadline')
        (self.stop / 'STOP').touch()
        sql(self.owner, 'UPDATE intake_leases SET terminal=1 WHERE lease=?', LEASE)
        self.assertEqual(self.pending_command('tool-pending'), [record])
        self.assertEqual(self.pending_command('tool-ack', 'a' * 64), {'removed': 0})
        self.assertEqual(self.pending_command('tool-ack', record['id']), {'removed': 1})
        self.assertEqual(self.pending_command('tool-ack', record['id']), {'removed': 0})
        self.assertEqual(self.pending_command('tool-pending'), [])

    def test_tool_pending_drains_257_exact_observed_ids_over_bounded_pages(self):
        for i in range(86):
            agent = AGENT + i
            lease = f'bulk-fixture-{i}' if i else LEASE
            scope = self.admit(lease, f'L-bulk-fixture-{i}', 1 + i, agent) if i else self.scope
            for j, code in enumerate(TOOL_CODES[:2] if i == 85 else TOOL_CODES):
                self.commit_attempt(code, attempt=ATTEMPT + 3 * i + j, agent=agent, scope=scope,
                                    lane='cheap', kind=TOOL_KIND)
            for _ in range(2):
                _, incomplete = scan_tools(self.owner, self.registry, self.state, self.now, lambda: True)
                self.assertFalse(incomplete)
            sql(self.owner, 'UPDATE intake_leases SET terminal=1 WHERE lease=?', lease)
        ids, sizes, codes = set(), [], []
        while page := self.pending_command('tool-pending'):
            batch = [row['id'] for row in page]
            self.assertEqual(len(set(batch)), len(batch))
            self.assertFalse(ids.intersection(batch))
            sizes.append(len(batch))
            ids.update(batch)
            codes.extend(row['code'] for row in page)
            self.assertEqual(self.pending_command('tool-ack', *batch), {'removed': len(batch)})
        self.assertEqual(sizes, [PENDING_PAGE] * 10 + [17])
        self.assertEqual(codes, [*TOOL_CODES] * 85 + list(TOOL_CODES[:2]))
        self.assertEqual(self.watch(tool_opt_in=True), [])
