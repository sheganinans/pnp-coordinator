"""Separate cut eligibility from the bounded authoritative checker-row binding."""
from datetime import datetime
import subprocess
from uuid import UUID

from _upstream_controls import GAP_ID, IMPORT, ROW_FIELDS, ROW_LIMIT, _fetch_refute_row, _row_json

OUTSIDE = 'lean/PEqualNP/Outside/'


def is_cut(receipt):
    """Recognize the explicit receipt label, not request intent or lease pricing."""
    gap = receipt.get('gap') if isinstance(receipt, dict) else None
    return isinstance(gap, dict) and gap.get('kind') == 'cut'


def _stem(gap):
    gap_id = gap.get('id') if isinstance(gap, dict) else None
    if not isinstance(gap_id, str) or len(gap_id) > 160 or not GAP_ID.fullmatch(gap_id):
        raise ValueError('invalid cut parent ID')
    stem = gap_id.replace('-', '_')
    if gap.get('file') != f'{OUTSIDE}{stem}.lean' or gap.get('module') != f'PEqualNP.Outside.{stem}':
        raise ValueError('invalid cut parent file or module')
    return stem


def path(gap, number):
    """Derive a numbered child only from a canonical parent row."""
    if type(number) is not int or not 1 <= number <= 999:
        raise ValueError('cut number must be an integer in 1..999')
    return f'{OUTSIDE}R_{_stem(gap)[2:]}_{number}.lean'


def allowed(receipt):
    """Validate local generation eligibility; use bind() before a full check or race."""
    if not isinstance(receipt, dict):
        return False
    gap, lease = receipt.get('gap'), receipt.get('lease')
    if not isinstance(gap, dict) or not isinstance(lease, dict) or gap.get('reductions') is not True:
        return False
    terms = lease.get('terms')
    if not is_cut(receipt) and not (gap.get('kind', 'check') in ('prove', 'check')
                                    and isinstance(terms, dict) and terms.get('reductions_open') is True):
        return False
    if receipt.get('shard') is not None or receipt.get('shards') is not None or gap.get('shard_spec'):
        return False
    token, expiry = lease.get('id'), lease.get('expires_at')
    statement, imports = gap.get('statement'), gap.get('imports')
    try:
        _stem(gap)
        if (not isinstance(token, str) or str(UUID(token)) != token
                or not isinstance(expiry, str) or datetime.fromisoformat(expiry).utcoffset() is None
                or not isinstance(statement, str) or not statement.strip() or '\0' in statement
                or not isinstance(imports, list) or len(imports) > 64
                or not all(isinstance(item, str) and len(item) <= 192 and IMPORT.fullmatch(item)
                           for item in imports)):
            return False
        statement.encode('utf-8')
    except (ValueError, OverflowError):
        return False
    return True


def bind(raw):
    """Reobserve the exact open parent and return only its normalized checker fields."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= ROW_LIMIT:
        raise ValueError('invalid cut receipt')
    try:
        receipt = _row_json(raw)
    except (ValueError, RecursionError):
        raise ValueError('invalid cut receipt') from None
    if not allowed(receipt):
        raise ValueError('receipt does not authorize a reduction')
    gap = receipt['gap']
    try:
        data = _row_json(_fetch_refute_row(gap['id']))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ValueError('authoritative cut row unavailable or malformed') from None
    rows = data.get('gaps') if isinstance(data, dict) else None
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or data.get('checked', []) != [] or data.get('withdrawn', []) not in ([], {})
            or any(data.get(key, False) is not False for key in ('halt', 'halted', 'stop', 'stopped', 'error'))):
        raise ValueError('authoritative cut row is not uniquely open')
    row = rows[0]
    expected = {key: gap[key] for key in ROW_FIELDS}
    if any(row.get(key) != value for key, value in expected.items()):
        raise ValueError('authoritative cut row does not match the receipt')
    if row.get('kind', 'check') != 'check' or row.get('reductions') is not True:
        raise ValueError('authoritative cut row does not allow reductions')
    return dict(expected, kind='check', reductions=True)
