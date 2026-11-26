"""Load once in Main's Python eval: `%load lead_tools.py`. Mount per proof lead only."""
from hashlib import sha256 as _lead_digest
from pathlib import Path as _LeadPath
import sqlite3 as _lead_sqlite

import desk as _lead_desk
import lifecycle as _lead_jobs

_mounted_leads = {}


def mount_lead(run, *, work=_lead_desk.WORK, assistance=False):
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
        Work/repair and then call again with corrected bytes. Queued is not confirmed.
        Never include credentials or private receipt content in evidence.
        """
        try:
            if action == 'status' and not (reason or evidence or filename or sha256):
                return _lead_jobs.inspect(work, token)
            if action == 'finish' and not (filename or sha256):
                return _lead_jobs.finish(work, token, reason, evidence)
            if action == 'submit' and not (reason or evidence):
                return _lead_jobs.submit(work, token, filename, sha256)
            if assistance:
                if action == 'assist' and evidence and not (reason or filename or sha256):
                    return _lead_jobs.helper_assist(work, token, evidence)
                if action == 'assist_status' and not (reason or evidence or filename or sha256):
                    return _lead_jobs.helper_assist(work, token)
            return {'error': 'Use one of the actions in this exact-run tool description.'}
        except (_lead_desk.DeskError, ValueError) as exc:
            return {'error': str(exc)}
        except (OSError, _lead_sqlite.Error):
            return {'error': 'Local completion state or candidate could not be read; inform Main.'}

    description = complete.__doc__ or ''
    if assistance:
        description += ('\nassist: evidence = standalone helper premise for a complete or imminently PR-ready proof.'
                        '\nassist_status: read this exact run/revision help or matching reusable work; never wait to submit.')
    tool(complete, name=name, description=description)  # type: ignore[name-defined]
    _mounted_leads[key] = name
    return name
