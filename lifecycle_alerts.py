"""Forward existing lifecycle journal alerts; redact and bind uncertain final beats."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

_PATTERN = re.compile(
    r'^lifecycle (candidate-ready|check-timeout|check-resource-fault|repair|blocked|reconcile|final_beat_uncertain) '
)
_FINAL_BEAT = re.compile(r'^lifecycle final_beat_uncertain (L-[a-z0-9]+(?:-[a-z0-9]+)+)(?=[:\s]|$)')
_REQUEST = re.compile(r': request ([0-9a-f]{24}) uncertain\b')
_LEDGER = Path(__file__).resolve().parent / '.workdir' / 'desk' / 'state.sqlite3'


def _binding(ledger, request, gap, at):
    try:
        with closing(sqlite3.connect(ledger.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.10)) as db:
            row = db.execute('''SELECT j.run,j.revision FROM request r
                JOIN lease l ON l.id=r.lease JOIN lead_job j ON j.lease=r.lease
                WHERE r.id=? AND r.action='beat' AND r.gap=? AND l.gap=? AND r.sent<=?
                  AND j.submitted_at<=? AND j.ready IS NOT NULL AND j.commit_sha IS NOT NULL''',
                             (request, gap, gap, at, at)).fetchone()
    except (OSError, sqlite3.Error):
        return {}
    if row and isinstance(row[0], str) and type(row[1]) is int and row[1] > 0:
        run = Path(row[0]).name
        if run.startswith(gap + '-') and re.fullmatch(r'[A-Za-z0-9_.-]+', run):
            return {'run': run, 'revision': row[1]}
    return {}


def _alert(record, ledger):
    message = record.get('MESSAGE') if isinstance(record, dict) else None
    if not isinstance(message, str) or (match := _PATTERN.match(message)) is None:
        return None
    if match[1] != 'final_beat_uncertain':
        return message
    fields = {}
    at = None
    try:
        at = int(record['__REALTIME_TIMESTAMP']) / 1_000_000
        fields['at'] = datetime.fromtimestamp(at, timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        at = None
    if final := _FINAL_BEAT.match(message):
        fields['gap'] = final[1]
        if at is not None and (request := _REQUEST.match(message, final.end())):
            fields.update(_binding(ledger, request[1], final[1], at))
    return 'lifecycle final_beat_uncertain ' + json.dumps(fields, separators=(',', ':'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--journal-pattern', action='store_true')
    parser.add_argument('--ledger', type=Path, default=_LEDGER)
    args = parser.parse_args()
    if args.journal_pattern:
        print(_PATTERN.pattern)
        return
    for line in sys.stdin:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if alert := _alert(record, args.ledger):
            print(alert, flush=True)


if __name__ == '__main__':
    main()
