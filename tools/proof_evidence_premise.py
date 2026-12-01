"""Reduce reviewed, exact-context premise checks to a stable Ops alert cohort."""

from hashlib import sha256
import json
import re


CONTEXT = ('gap', 'statement_sha256', 'assumptions_sha256', 'lean_mode', 'premise')
DIGEST_FIELDS = ('statement_sha256', 'assumptions_sha256', 'evidence_sha256')
ID_LIMITS = {'gap': 64, 'lean_mode': 96, 'premise': 96, 'run': 128, 'independence_group': 128}
FIELDS = set(DIGEST_FIELDS) | ID_LIMITS.keys() | {'result'}
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]*')
DIGEST = re.compile(r'[0-9a-f]{64}')
RESULTS = ('failed', 'passed', 'timeout', 'inconclusive')


def _validate(record):
    if not isinstance(record, dict) or record.keys() != FIELDS:
        raise ValueError('invalid premise check fields')
    for field in DIGEST_FIELDS:
        value = record[field]
        if not isinstance(value, str) or len(value) != 64 or not DIGEST.fullmatch(value):
            raise ValueError(f'invalid premise check {field}')
    for field, limit in ID_LIMITS.items():
        value = record[field]
        if not isinstance(value, str) or len(value) > limit or not IDENTIFIER.fullmatch(value):
            raise ValueError(f'invalid premise check {field}')
    if record['result'] not in RESULTS:
        raise ValueError('invalid premise check result')


def _initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS proof_evidence_premise_checks (
        cohort TEXT NOT NULL,
        checked_run TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        independence_group TEXT NOT NULL,
        distinct_check INTEGER NOT NULL,
        PRIMARY KEY (cohort, checked_run, source_sha256, independence_group)
    ) WITHOUT ROWID''')
    db.execute('''CREATE INDEX IF NOT EXISTS proof_evidence_premise_sources
        ON proof_evidence_premise_checks(cohort, source_sha256)''')
    db.execute('''CREATE INDEX IF NOT EXISTS proof_evidence_premise_groups
        ON proof_evidence_premise_checks(cohort, independence_group) WHERE distinct_check = 1''')


def review_premise(db, record):
    """Record a failed check in the caller's transaction; return a new group's alert, if any."""
    _validate(record)
    if record['result'] != 'failed':
        return None

    context = json.dumps([record[field] for field in CONTEXT], separators=(',', ':'))
    cohort = 'premise:' + sha256(context.encode('ascii')).hexdigest()
    run, evidence, group = (record[field] for field in ('run', 'evidence_sha256', 'independence_group'))
    _initialize(db)
    run_seen, evidence_seen, group_seen, prior_check = db.execute('''SELECT
        EXISTS(SELECT 1 FROM proof_evidence_premise_checks WHERE cohort = :cohort AND checked_run = :run),
        EXISTS(SELECT 1 FROM proof_evidence_premise_checks WHERE cohort = :cohort AND source_sha256 = :evidence),
        EXISTS(SELECT 1 FROM proof_evidence_premise_checks
               WHERE cohort = :cohort AND distinct_check = 1 AND independence_group = :group),
        EXISTS(SELECT 1 FROM proof_evidence_premise_checks WHERE cohort = :cohort AND distinct_check = 1)
    ''', dict(cohort=cohort, run=run, evidence=evidence, group=group)).fetchone()

    # Even non-independent reports reserve their run and source identities, so changing
    # the other fields cannot turn a previously seen run or source into a fresh check.
    distinct = not (run_seen or evidence_seen)
    db.execute('''INSERT INTO proof_evidence_premise_checks
        (cohort, checked_run, source_sha256, independence_group, distinct_check) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(cohort, checked_run, source_sha256, independence_group) DO NOTHING
    ''', (cohort, run, evidence, group, distinct))
    if distinct and not group_seen and prior_check:
        return cohort, 'ops', f"Repeated failed premise: {record['gap']} / {record['premise']}"
    return None
