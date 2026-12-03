"""Load in Main's Python eval with `%load lead_tools.py`.

Mount per proof lead at dispatch. After a cold revive, the same name in
Main's kernel does not restore the original child's tool. If it is missing,
Main can mediate with `LeadRecovery(run=RUN, session=SESSION, job=JOB,
agent=AGENT)` using the original verified native receipt. Never mount or send
the recovery helper or its credentials to a worker.

Refresh changed desk and lifecycle imports before reloading this file in a
retained kernel. Reloading only affects future mounts.
"""
from hashlib import sha256 as _lead_digest
from pathlib import Path as _LeadPath
import sqlite3 as _lead_sqlite

import desk as _lead_desk
from lead_recovery import LeadRecovery as LeadRecovery
import lifecycle as _lead_jobs

_LEAD_WRITER_WAIT_MS = 120_000
_LEAD_COMPLETION_NEXT = ('No decision was acknowledged. Correct a definite input error, or read exact status '
                         'and inform Main before ending. Do not replay an uncertain write.')


def _lead_error(message, action):
    result = {'error': message}
    if action in ('finish', 'submit'):
        result['next'] = _LEAD_COMPLETION_NEXT
    return result

# An explicit reload updates future mounts without replacing registered closures.
if '_mounted_leads' not in globals():
    _mounted_leads = {}


def mount_lead(run, *, work=_lead_desk.WORK):
    """Bind an opaque native tool name to one prepared run; never pass its token."""
    run = _LeadPath(run).absolute()
    key = (work, run)
    if key in _mounted_leads:
        return _mounted_leads[key]
    token = _lead_jobs.mount_token(work, run)
    name = 'lead_complete_' + _lead_digest(str(run).encode()).hexdigest()[:16]

    def complete(action: str, reason: str = '', evidence: str = '', filename: str = '', sha256: str = '') -> dict:
        """One dispatched grant only. status: no arguments. finish: reason + evidence.
        submit: scratch basename + SHA-256 of an ordinary one-file Lean candidate.
        Leave reason empty for submit; optional evidence is ignored, not a verdict.
        Work/repair and then call again with corrected bytes. Queued is not confirmed.
        An error is not a recorded decision. Do not end silently in working or repair.
        An interrupted local write may still finish. If uncertain, inform Main; do not replay.
        Never include credentials or private receipt content in evidence.
        """
        try:
            if action == 'status' and not (reason or evidence or filename or sha256):
                return _lead_jobs.inspect(work, token)
            if action == 'finish' and not (filename or sha256):
                return _lead_jobs.finish(work, token, reason, evidence, acquire_timeout_ms=_LEAD_WRITER_WAIT_MS)
            if action == 'submit':
                if reason:
                    return _lead_error('Submit takes filename and sha256; reason is only for finish.', action)
                return _lead_jobs.submit(work, token, filename, sha256, acquire_timeout_ms=_LEAD_WRITER_WAIT_MS)
            return _lead_error('Use one of the actions in this exact-run tool description.', action)
        except (_lead_desk.DeskError, ValueError) as exc:
            return _lead_error(str(exc), action)
        except (OSError, _lead_sqlite.Error):
            return _lead_error('Local completion state or candidate could not be read; inform Main.', action)

    tool(complete, name=name, description=complete.__doc__ or '')  # type: ignore[name-defined]
    _mounted_leads[key] = name
    return name
