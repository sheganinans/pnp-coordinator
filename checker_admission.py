"""Opt-in admission for trusted checks; only the kernel enforces live group limits."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat

GiB = 1 << 30
MAX_SLOTS = 8
CHECKER_ONLY_SLOTS = 2
MIN_RESERVE = 16 * GiB
_MAX_CONFIG_BYTES = 4096


@dataclass(frozen=True)
class Resources:
    memory: int
    swap: int


@dataclass(frozen=True)
class Policy:
    slots: int
    check: Resources
    aggregate: Resources
    diagnostics: Resources
    host_reserve: int
    qualified_boot_id: str | None


@dataclass(frozen=True)
class Host:
    available: int
    aggregate: Resources
    checker: Resources
    checker_anon: int = 0


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate field')
        result[name] = value
    return result


def _valid_boot_id(value):
    return isinstance(value, str) and re.fullmatch(
        r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) is not None


def load(path, *, checker_only=False):
    """Read a complete private snapshot; operators must replace it atomically, not edit it in place."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        before = os.fstat(file.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
                or before.st_mode & 0o077 or before.st_nlink != 1):
            raise ValueError('expected a private owner-only regular file')
        contents = file.read(_MAX_CONFIG_BYTES + 1)
        after = os.fstat(file.fileno())
    if (len(contents) > _MAX_CONFIG_BYTES or len(contents) != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns):
        raise ValueError('invalid config snapshot')
    data = json.loads(contents, object_pairs_hook=_unique_object)
    fields = {'slots', 'check_memory_bytes', 'check_swap_bytes', 'aggregate_memory_bytes',
              'aggregate_swap_bytes', 'host_reserve_bytes'}
    if not checker_only:
        fields |= {'diagnostic_memory_bytes', 'diagnostic_swap_bytes', 'diagnostics_qualified_boot_id'}
    if type(data) is not dict or data.keys() != fields:
        raise ValueError('unexpected config fields')

    def integer(name, lower, upper=(1 << 63) - 1):
        value = data[name]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f'invalid {name}')
        return value

    boot = None
    diagnostics = Resources(0, 0)
    if not checker_only:
        boot = data['diagnostics_qualified_boot_id']
        if not _valid_boot_id(boot):
            raise ValueError('invalid diagnostics_qualified_boot_id')
        diagnostics = Resources(integer('diagnostic_memory_bytes', 1), integer('diagnostic_swap_bytes', 0))
    check = Resources(integer('check_memory_bytes', 1, 16 * GiB),
                      integer('check_swap_bytes', 0, GiB))
    page_size = os.sysconf('SC_PAGE_SIZE')
    if check.memory % page_size or check.swap % page_size:
        raise ValueError('check limits must be host-page aligned')
    return Policy(integer('slots', 1, CHECKER_ONLY_SLOTS if checker_only else MAX_SLOTS), check,
                  Resources(integer('aggregate_memory_bytes', 1), integer('aggregate_swap_bytes', 0)),
                  diagnostics, integer('host_reserve_bytes', MIN_RESERVE), boot)


def _bounds(group):
    memory = int((group / 'memory.max').read_text())
    swap = int((group / 'memory.swap.max').read_text())
    if memory <= 0 or swap < 0:
        raise ValueError('invalid live group limits')
    return Resources(memory, swap)


def _checker_anon(group):
    """Use resident anonymous charge only, not file cache, reclaimable slab, or swap."""
    try:
        with (group / 'memory.stat').open() as file:
            for line in file:
                name, _, value = line.partition(' ')
                if name == 'anon':
                    return max(0, int(value))
    except (OSError, ValueError):
        pass
    # Without a usable charge measurement, budget every outstanding byte again.
    return 0


def qualify(policy, *, proc=Path('/proc'), cgroup=Path('/sys/fs/cgroup')):
    """Read live kernel bounds; only full mode also attests all diagnostic placement."""
    boot = policy.qualified_boot_id
    if boot is not None and (proc / 'sys/kernel/random/boot_id').read_text().strip() != boot:
        raise ValueError('diagnostic coverage not attested for this boot')
    uid = os.geteuid()
    group = (cgroup / 'user.slice' / f'user-{uid}.slice' / f'user@{uid}.service'
             / 'pnp.slice' / 'pnp-heavy.slice')
    # A checker-only baseline has no dependency on or claim about diagnostic placement.
    checker_group = group / 'pnp-heavy-checkers.slice'
    checker = _bounds(checker_group)
    aggregate = checker if boot is None else _bounds(group)
    if boot is not None:
        diagnostics = _bounds(group / 'pnp-heavy-diagnostics.slice')
        if diagnostics.memory > policy.diagnostics.memory or diagnostics.swap > policy.diagnostics.swap:
            raise ValueError('diagnostic group exceeds its reservation')
    checker_anon = _checker_anon(checker_group)
    values = {}
    with (proc / 'meminfo').open() as file:
        for line in file:
            name, _, value = line.partition(':')
            if name in ('MemTotal', 'MemAvailable'):
                amount, unit = value.split()
                if unit != 'kB':
                    raise ValueError('unexpected memory reporting unit')
                values[name] = int(amount) * 1024
    total = values.get('MemTotal', 0)
    available = values.get('MemAvailable', -1)
    if not 0 <= available <= total or aggregate.memory > total - policy.host_reserve:
        raise ValueError('unqualified host memory bound')
    return Host(available, aggregate, checker, min(checker_anon, total - available))


def _valid_custody_record(record, attempt):
    if not isinstance(record, dict):
        return False
    unit = record.get('unit')
    source = record.get('source_sha256')
    owner = record.get('owner_invocation')
    cgroup = record.get('cgroup')
    memory = record.get('memory_bytes')
    swap = record.get('swap_bytes')
    return (isinstance(unit, str) and re.fullmatch(r'pnp-trusted-checker-[0-9a-f]{32}\.service', unit)
            and _valid_boot_id(record.get('boot_id')) and record.get('attempt') == attempt
            and isinstance(source, str) and re.fullmatch(r'[0-9a-f]{64}', source)
            and isinstance(owner, str) and re.fullmatch(r'[0-9a-f]{32}', owner)
            and isinstance(cgroup, str) and cgroup.startswith('/')
            and cgroup.endswith(f'/pnp-heavy-checkers.slice/{unit}')
            and type(memory) is int and 0 < memory <= 16 * GiB
            and type(swap) is int and 0 <= swap <= GiB)


def scan_custody(root, *, proc=Path('/proc')):
    """Return (unknown custody, exact no-verdict faults, exact reaped cancellations)."""
    faults = {}
    cancelled = set()
    boot = None
    unresolved = False
    try:
        runs = list(root.iterdir())
    except FileNotFoundError:
        return False, faults, cancelled
    except OSError:
        return True, faults, cancelled
    try:
        for run in runs:
            for revision in run.iterdir() if run.is_dir() else ():
                for attempt in revision.iterdir() if revision.is_dir() else ():
                    if not attempt.name.startswith('attempt.') or not attempt.is_dir():
                        continue
                    try:
                        path = attempt / 'check-unit.json'
                        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                                unresolved = True
                                continue
                            payload = file.read(_MAX_CONFIG_BYTES + 1)
                            if len(payload) > _MAX_CONFIG_BYTES:
                                unresolved = True
                                continue
                            record = json.loads(payload, object_pairs_hook=_unique_object)
                    except FileNotFoundError:
                        continue
                    except (OSError, ValueError, RecursionError):
                        unresolved = True
                        continue
                    if (not _valid_custody_record(record, attempt.name)
                            or not re.fullmatch(r'[1-9][0-9]*', revision.name)):
                        unresolved = True
                        continue
                    key = run.name, revision.name, record['source_sha256']
                    status = record.get('status')
                    outcome, fault = record.get('outcome'), record.get('fault')
                    has_fault = outcome == 'fault' and isinstance(fault, str) and bool(fault)
                    if status == 'pending':
                        if not (has_fault or ('outcome' not in record and 'fault' not in record)):
                            unresolved = True
                            continue
                        if boot is None:
                            try:
                                observed = (proc / 'sys/kernel/random/boot_id').read_text().strip()
                                boot = observed if _valid_boot_id(observed) else ''
                            except (OSError, ValueError):
                                boot = ''
                        if not boot or boot == record['boot_id']:
                            unresolved = True
                        else:
                            # The old transient unit cannot survive a kernel reboot,
                            # but the reboot does not establish a checker verdict.
                            faults.setdefault(key, f"{record['unit']}: previous boot {record['boot_id']} ended "
                                                   "checker custody; no verdict; see original check-unit.json")
                    elif status != 'reaped':
                        unresolved = True
                    elif has_fault:
                        faults[key] = fault
                    elif outcome not in ('exited', 'cancelled', 'deadline') or fault is not None or 'fault' not in record:
                        unresolved = True
                    elif outcome == 'cancelled':
                        cancelled.add(key)
    except (OSError, ValueError, RecursionError):
        unresolved = True
    # Unknown custody could belong to the same cancellation. A no-verdict fault
    # also takes precedence over a cancellation from another attempt at that revision.
    return unresolved, faults, set() if unresolved else cancelled.difference(faults)


class Admission:
    def __init__(self, path, *, checker_only=False):
        self.path = path
        self.checker_only = checker_only
        self.policy = None
        self.host = None
        self._fault = False
        self.unresolved_prior_custody = False

    def refresh(self):
        """Retain the previous policy on malformed input; return a newly entered config fault."""
        try:
            self.policy = load(self.path, checker_only=self.checker_only)
        except (OSError, ValueError, RecursionError):
            new_fault = not self._fault
            self._fault = True
        else:
            self._fault = new_fault = False
        self.host = None
        if self.policy is not None:
            try:
                self.host = qualify(self.policy)
            except (OSError, ValueError):
                pass
        return new_fault

    def state(self, reserved):
        policy, host = self.policy, self.host
        occupied = len(reserved)
        memory = sum(mem for mem, _ in reserved)
        swap = sum(swp for _, swp in reserved)
        mode = 'checker-only' if self.checker_only else 'checker-and-diagnostics'
        state = dict(mode=mode, configured_slots=None, effective_slots=0, occupied_slots=occupied,
                     over_limit=False, reserved_memory_bytes=memory, reserved_swap_bytes=swap,
                     gate='no-valid-config')
        if self.unresolved_prior_custody:
            state['gate'] = 'unresolved-prior-unit-custody'
        if policy is None:
            return state
        diagnostics = policy.diagnostics
        memory_limit = policy.aggregate.memory - diagnostics.memory
        swap_limit = policy.aggregate.swap - diagnostics.swap
        state.update(configured_slots=policy.slots, check_memory_bytes=policy.check.memory,
                     check_swap_bytes=policy.check.swap, aggregate_memory_bytes=policy.aggregate.memory,
                     aggregate_swap_bytes=policy.aggregate.swap, diagnostic_memory_bytes=diagnostics.memory,
                     diagnostic_swap_bytes=diagnostics.swap, host_reserve_bytes=policy.host_reserve,
                     gate=state['gate'] if self.unresolved_prior_custody else 'unqualified-host')
        if host is not None:
            memory_limit = min(memory_limit, host.aggregate.memory - diagnostics.memory, host.checker.memory)
            swap_limit = min(swap_limit, host.aggregate.swap - diagnostics.swap, host.checker.swap)
        over = occupied > policy.slots or memory > memory_limit or swap > swap_limit
        state['over_limit'] = over
        if host is None or self.unresolved_prior_custody:
            return state
        # MemAvailable already reflects resident checker anon. Credit it only against
        # outstanding checker reservations; diagnostics and aggregate caps stay gross.
        outstanding = memory - min(memory, host.checker_anon)
        headroom = host.available - policy.host_reserve - diagnostics.memory - outstanding
        extra = min(policy.slots - occupied, (memory_limit - memory) // policy.check.memory)
        if policy.check.swap:
            extra = min(extra, (swap_limit - swap) // policy.check.swap)
        extra = min(extra, headroom // policy.check.memory) if not over else 0
        state['effective_slots'] = min(policy.slots, occupied + max(0, extra))
        if over:
            state['gate'] = 'over-limit'
        elif occupied >= policy.slots:
            state['gate'] = 'qualified'
        elif headroom < policy.check.memory:
            state['gate'] = 'headroom'
        elif extra <= 0:
            state['gate'] = 'aggregate-budget'
        else:
            state['gate'] = 'qualified'
        return state

    def next_resources(self, reserved):
        state = self.state(reserved)
        if state['occupied_slots'] >= state['effective_slots']:
            return None
        check = self.policy.check
        return check.memory, check.swap
