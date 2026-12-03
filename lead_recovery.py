"""Main-only mediation for a cold-revived native lead whose scoped tool is absent.

Main verifies the real job and original agent/transcript before resuming it by
ID. Use the recorded receipt, not coordinates supplied by a worker. Relay only
status and accept only the original agent's candidate or disposition. Do not
mediate concurrently with a working child tool, or invoke task/record dispatch.
"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast

import desk
import lifecycle
import native_dispatch


class CompletionStatus(TypedDict):
    gap: str
    phase: str
    revision: int
    reason: str | None
    release: str | None
    message: str | None
    pr: int | None
    stale: bool


class RecoveryStatus(CompletionStatus):
    stopped: bool
    accepting: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class LeadRecovery:
    """Exact native receipt; never register this as a worker tool.

    Read ``status()`` first. For a still-accepting lead, pass its observed phase
    and revision to ``submit`` or ``finish``. This is a preflight, not an atomic
    compare-and-swap with the lifecycle writer. Use one Main decision path for
    this lead and reconcile any refusal or uncertain result before acting again.
    An accepted submission or release queue entry is local only, not
    confirmation of a check, publication or desk release.
    """

    run: str | Path
    session: str
    job: str
    agent: str
    work: Path = field(default=desk.WORK, repr=False)

    def _current(self) -> tuple[Path, str, RecoveryStatus]:
        desk.require(Path(self.run).is_absolute(), 'expected the exact absolute prepared run')
        work, run = lifecycle._run_paths(self.work, self.run)
        observed_stop = desk._observed_stop(work)
        with lifecycle._reader(work) as db:
            row = (db.execute('''
                SELECT j.lease, j.cap_hash FROM lead_job j
                JOIN native_dispatch n ON n.lease=j.lease AND n.run=j.run AND n.ref=j.base
                JOIN dispatched d ON d.lease=j.lease
                WHERE j.run=? AND n.session=? AND n.job=? AND n.agent=? AND n.phase='dispatched'
                ''', (str(run), self.session, self.job, self.agent)).fetchone()
                if db is not None and lifecycle._has_table(db) and native_dispatch._has_table(db) else None)
            if row is None:
                raise desk.DeskError('no matching original native dispatch receipt')
            stopped = bool(desk._latched_stop(db) or observed_stop)
        token = lifecycle.mount_token(work, run)
        desk.require(lifecycle._cap_hash(token) == row['cap_hash'],
                     'original completion binding changed; reconcile the receipt')
        status = cast(CompletionStatus, lifecycle.inspect(work, token))
        retired = lifecycle._authorization(work)
        accepting = (not stopped and not status['stale'] and status['release'] is None
                     and status['phase'] in lifecycle.LEAD_PHASES and retired is not None
                     and row['lease'] not in retired)
        return work, token, {**status, 'stopped': stopped, 'accepting': accepting}

    def status(self) -> RecoveryStatus:
        """Read a redacted status, including stopped, stale and closed scopes."""
        return self._current()[2]

    def _decision_token(self, phase: str, revision: int) -> tuple[Path, str]:
        work, token, status = self._current()
        desk.require(not status['stopped'], 'upstream STOP blocks new recovery decisions')
        desk.require(status['accepting'], 'original lead is not accepting a completion decision')
        desk.require(type(revision) is int and (phase, revision) == (status['phase'], status['revision']),
                     'original lead status changed; read current phase and revision')
        # The writer rechecks current generation eligibility and eligible phases,
        # not the observed revision. These operations send no remote effects.
        return work, token

    def submit(self, *, phase: str, revision: int, filename: str, sha256: str) -> CompletionStatus:
        """Freeze a basename and matching SHA-256 from this exact run's scratch."""
        work, token = self._decision_token(phase, revision)
        return cast(CompletionStatus, lifecycle.submit(work, token, filename, sha256))

    def finish(self, *, phase: str, revision: int, reason: str, evidence: str) -> CompletionStatus:
        """Record an unresolved reason and short credential-free evidence."""
        work, token = self._decision_token(phase, revision)
        return cast(CompletionStatus, lifecycle.finish(work, token, reason, evidence))
