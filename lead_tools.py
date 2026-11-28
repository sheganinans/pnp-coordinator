"""Load once in Main's Python eval: `%load lead_tools.py`. Mount per proof lead only."""
from hashlib import sha256 as _lead_digest
from pathlib import Path as _LeadPath
import sqlite3 as _lead_sqlite

import desk as _lead_desk
import lifecycle as _lead_jobs

_mounted_leads = {}


def mount_lead(run, *, work=_lead_desk.WORK):
    """Bind an opaque native tool name to one prepared run; never pass its token."""
    run = _LeadPath(run).absolute()
    key = (work, run)
    if key in _mounted_leads:
        return _mounted_leads[key]
    token = _lead_jobs.mount_token(work, run)
    name = 'lead_complete_' + _lead_digest(str(run).encode()).hexdigest()[:16]

    def complete(action: str, reason: str = '', evidence: str = '', filename: str = '', sha256: str = '',
                 value: int | None = None, cut: int | None = None) -> dict:
        """One dispatched grant only. status: no arguments. value: value=K returns the exact theorem.
        submit: scratch basename + SHA-256 of one complete Lean candidate (also value=K for a
        value grant, or cut=N for a permitted reduction). Search witnesses are complete Lean proofs.
        finish: unresolved reason + evidence; for exhausted only, add the assigned search program's
        scratch basename + SHA-256 and evidence of complete coverage. Never report a timeout as exhaustion.
        Work/repair and then call again with corrected bytes. Queued is not confirmed.
        Never include credentials or private receipt content in evidence.
        """
        try:
            if action == 'status' and not (reason or evidence or filename or sha256) and value is None and cut is None:
                return _lead_jobs.inspect(work, token)
            if action == 'value' and not (reason or evidence or filename or sha256) and value is not None and cut is None:
                return _lead_jobs.choose_value(work, token, value)
            if action == 'finish' and value is None and cut is None:
                return _lead_jobs.finish(work, token, reason, evidence, filename=filename or None, sha256=sha256 or None)
            if action == 'submit' and not (reason or evidence):
                return _lead_jobs.submit(work, token, filename, sha256, value=value, cut=cut)
            return {'error': 'Use one of the actions in this exact-run tool description.'}
        except (_lead_desk.DeskError, ValueError) as exc:
            return {'error': str(exc)}
        except (OSError, _lead_sqlite.Error):
            return {'error': 'Local completion state or candidate could not be read; inform Main.'}

    tool(complete, name=name, description=complete.__doc__ or '')  # type: ignore[name-defined]
    _mounted_leads[key] = name
    return name
