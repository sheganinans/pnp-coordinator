"""Owner-only supervisor telemetry: aggregates, not journal or task data."""
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Thread
import time
from typing import Literal, TypedDict


_AdmissionGate = Literal['open', 'config-error', 'unarmed', 'stopping', 'worker-limit',
                         'acquisition-limit', 'no-reusable', 'generation-unavailable']
_AdmissionBlock = Literal['state', 'retry', 'work']
_Lane = Literal['admission', 'check', 'status', 'renew', 'write', 'control', 'launch']


class _Blocked(TypedDict):
    state: int
    retry: int
    work: int


class _Admission(TypedDict):
    configured: int
    charged: int
    headroom: int
    reusable: int
    available: int
    acquiring: int
    acquisition_limit: int
    armed: bool
    gate: _AdmissionGate
    blocked: _Blocked


class _ActivityCounts(TypedDict):
    queued: int
    running: int


class _CheckerTypes(TypedDict):
    proof: _ActivityCounts
    split: _ActivityCounts
    other: _ActivityCounts


class _LaneSample(_ActivityCounts):
    oldest_seconds: float | None
    oldest_queued_seconds: float | None
    limit: int | None


class _Attention(TypedDict):
    uncertain_slots: int
    uncertain_actions: int
    oldest_uncertain_seconds: float | None
    due_soon: int
    overdue: int
    nearest_expiry_seconds: float | None
    checker_cleanup_unknown: int


class _Snapshot(TypedDict):
    version: Literal[1]
    observed_at: float
    admission: _Admission
    lanes: dict[_Lane, _LaneSample]
    checker_types: _CheckerTypes
    attention: _Attention


@dataclass(slots=True)
class _Activity:
    entered: float = field(default_factory=time.monotonic)
    running: bool = False


def _lane_samples(activities: Iterable[tuple[str, dict[_Lane, _Activity]]], limits: dict[_Lane, int | None],
                  now: float) -> tuple[dict[_Lane, _LaneSample], _CheckerTypes]:
    lanes: dict[_Lane, _LaneSample] = {
        lane: {'queued': 0, 'running': 0, 'oldest_seconds': None, 'oldest_queued_seconds': None, 'limit': limit}
        for lane, limit in limits.items()
    }
    checker_types: _CheckerTypes = {'proof': {'queued': 0, 'running': 0},
                                   'split': {'queued': 0, 'running': 0},
                                   'other': {'queued': 0, 'running': 0}}
    for kind, activity in activities:
        for lane, item in activity.items():
            sample = lanes[lane]
            age = now - item.entered
            state = 'running' if item.running else 'queued'
            sample[state] += 1
            sample['oldest_seconds'] = max(age, sample['oldest_seconds'] or 0.)
            if not item.running:
                sample['oldest_queued_seconds'] = max(age, sample['oldest_queued_seconds'] or 0.)
            if lane == 'check':
                # The action lane only routes native split additions here.
                checker_type = 'proof' if kind == 'check' else 'split' if kind == 'add' else 'other'
                checker_types[checker_type][state] += 1
    return lanes, checker_types


def _gone(row):
    return row.get('lease_gone') or row.get('lease_status') == 'gone'


def _uncertain(row):
    return (row.get('state') == 'uncertain' or bool(row.get('unresolved') or row.get('process_unknown')
                                                   or row.get('check_cleanup_unknown'))
            or bool(row.get('task') and not _gone(row) and row.get('lease_status', 'unknown') == 'unknown'))


def _attention(rows: Iterable[dict], observed_at: float) -> _Attention:
    sample: _Attention = {'uncertain_slots': 0, 'uncertain_actions': 0, 'oldest_uncertain_seconds': None,
                          'due_soon': 0, 'overdue': 0, 'nearest_expiry_seconds': None,
                          'checker_cleanup_unknown': 0}
    oldest = None
    unknown_age = False
    now_ms = observed_at * 1000
    for row in rows:
        sample['checker_cleanup_unknown'] += bool(row.get('check_cleanup_unknown'))
        sample['uncertain_actions'] += len(row.get('unresolved', {}))
        if _uncertain(row):
            sample['uncertain_slots'] += 1
            since = row.get('uncertain_since_ms')
            if type(since) is int and 0 < since <= now_ms:
                oldest = since if oldest is None else min(oldest, since)
            else:
                unknown_age = True
        until = row.get('until')
        if type(until) is not int or not row.get('task') or _gone(row):
            continue
        remaining = (until - now_ms) / 1000
        if remaining <= 0:
            sample['overdue'] += 1
        elif row.get('lease_status') == 'held':
            sample['due_soon'] += remaining <= 60
            nearest = sample['nearest_expiry_seconds']
            if nearest is None or remaining < nearest:
                sample['nearest_expiry_seconds'] = remaining
    if not unknown_age and oldest is not None:
        sample['oldest_uncertain_seconds'] = (now_ms - oldest) / 1000
    return sample


class _Publisher:
    """At most one write in flight; never make the owner wait for telemetry I/O."""

    def __init__(self, path: Path, write: Callable[[Path, dict], None]):
        self.path = path
        self.write = write
        self.next_at = 0.
        self.thread: Thread | None = None

    def poll(self, snapshot: Callable[[float, float], _Snapshot]) -> None:
        now = time.monotonic()
        if now < self.next_at:
            return
        self.next_at = now + 5
        if self.thread is not None and self.thread.is_alive():
            return
        try:
            data = snapshot(time.time(), now)
            self.thread = Thread(target=self._write, args=(data,), name='og-telemetry', daemon=True)
            self.thread.start()
        except Exception:
            pass  # telemetry must not prevent lease servicing

    def _write(self, data: _Snapshot) -> None:
        try:
            self.write(self.path, data)
        except Exception:
            pass  # leave the last complete sample to age out
