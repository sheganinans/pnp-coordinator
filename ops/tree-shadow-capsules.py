#!/usr/bin/env python3
"""Sample redacted evidence from exact native dispatch transcripts, without effects.

Coverage is about these bounded reads, not worker liveness, lease authority, or
absence of an event. Transcript markers are attestations of text, not verdicts.
Default selection is unclosed rows and closed rows with expiry in the last
24 hours or later (the ledger does not timestamp closure), with open rows
first. --job ignores that time window. checked_age is this revision's
check finish only when the ledger records a ready candidate.
"""
import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import heapq
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import TypedDict


TREES = 20
FILES = 12
EVENTS = 24
TAIL_BYTES = 256 * 1024
SESSION_ENTRIES = 32768
TREE_ENTRIES = 16384
RECENT = 24 * 60 * 60

UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
SESSION = re.compile(UUID, re.ASCII | re.IGNORECASE)
JOB = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,159}', re.ASCII)
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+', re.ASCII)
MESSAGE_ID = re.compile(rf'(?:[0-9a-f]{{8}}|{UUID})', re.ASCII)
TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)', re.ASCII)
PHASES = frozenset(('working', 'repair', 'queued', 'checking', 'check_cancelling', 'ready',
                    'push_pending', 'pushed', 'pr_wait', 'pr_pending', 'release', 'blocked', 'submitted'))
CLOSES = frozenset(('submitted', 'reduced', 'exhausted', 'hypothesis_too_weak', 'missing_lemma',
                    'statement_seems_false', 'does_not_elaborate', 'out_of_time', 'other',
                    'gone', 'inactive', 'superseded'))


class Coverage(TypedDict):
    ledger: str
    sessions: str
    selected: int
    files: int
    trees_with_files: int
    trees_with_events: int
    tail_limited: int
    files_limited: int
    invalid_bindings: int
    ambiguous_bindings: int
    tree_limit: bool


# Recognizers never interpolate a match, argument, path, code, or prose. A label
# can be true of what was mentioned even when the narrative itself is mistaken.
def rules(items):
    return tuple((label, re.compile(pattern, re.ASCII | re.IGNORECASE)) for label, pattern in items)


ASSISTANT_RULES = rules((
    ('no viable candidate reported', r'\b(?:no (?:complete |viable |accepted |exact )?(?:candidate|witness)|'
                                      r'no (?:lean[- ]checked|valid) (?:candidate|witness))\b'),
    ('original-semantics witness replay reported', r'\b(?:independently replayed|replayed (?:on|against) all|'
                                                   r'all[- ]row equivalent)\b'),
    ('parent asks for final specialist result', r'\b(?:worth waiting for|strongest result and its limits)\b'),
    ('uncertain remote effect reported', r'\b(?:ambiguous|uncertain|unconfirmed|unknown) (?:renewal|release|'
                                          r'publication|pr creation|remote effect)\b'),
    ('compiler wrapper workaround reported', r'\b(?:pinned (?:local )?(?:nix )?gcc|'
                                                r'installed gcc|nix (?:g\+\+|gcc)) wrapper\b'),
    ('diagnostic out of memory', r'\b(?:oom(?:[- ]kill(?:ed)?)?|out of memory|cannot allocate memory)\b'),
    ('missing path', r'\b(?:no such file or directory|wrong (?:checkout|path)|path (?:not found|does not exist)|'
                     r'(?:file|directory) (?:is missing|not found|does not exist))\b'),
    ('diagnostic build (proof.sh build)', r'\bproof\.sh[ \t]+build\b'),
    ('direct Lean diagnostic', r'\b(?:lake[ \t]+env[ \t]+lean|lake[ \t]+build|elan[ \t]+run)\b'),
    ('diagnostic killed (cause unconfirmed)', r'\b(?:sigkill|exit(?:ed with)? (?:status|code) 137)\b'),
    ('workaround or retry', r'\b(?:workaround|retry(?:ing| the build)?|retried|re[- ]?ran|rerunning)\b'),
    ('candidate frozen', r'\b(?:frozen candidate|candidate (?:is |was )?frozen|froze (?:the |a )?candidate)\b'),
    ('near-witness', r'\bnear[- ]witness\b'),
    ('candidate or witness', r'\b(?:complete candidate|proof candidate|candidate proof|candidate witness|'
                              r'found (?:a |the )?witness|witness (?:found|passes|fails)|'
                              r'candidate (?:is |looks )?(?:ready|complete)|'
                              r'(?:have|submitted|staged|checking) (?:a |the )?candidate)\b'),
    ('acknowledgment', r'\b(?:acknowledged|acknowledging|confirmed receipt|received (?:the |your )?(?:handoff|update))\b|^ack\b'),
    ('wait for result', r'\b(?:waiting|wait|awaiting) (?:on |for )?(?:the |a )?(?:check(?:er)?|build|'
                         r'specialist|result|confirmation|release|lead|publication|pr)\b'),
    ('handoff or closeout', r'\b(?:handoff|hand(?:ing|ed) (?:back|off)|close[- ]?out|closing out)\b'),
    ('finish or release', r'\b(?:called finish|finish (?:tool|with|as)|release (?:queued|confirmed)|'
                          r'(?:queued|confirmed) (?:the )?release|out_of_time|missing_lemma)\b'),
    ('check failure', r'\b(?:check(?:er)? failed|build failed|lean error|does not (?:compile|elaborate)|'
                      r'failed to (?:build|check|compile|elaborate))\b'),
    ('check passed', r'\b(?:check(?:er)? passed|build passed|compiled successfully|build succeeded)\b'),
))

TOOL_RULES = rules((
    ('Out of memory', r'\b(?:out of memory|cannot allocate memory|oom-kill(?:ed)?|std::bad_alloc)\b'),
    ('C or C++ compiler not found by shell', r'(?:^|:\s*)(?:g\+\+|c\+\+|gcc|cc|clang\+\+|clang): command not found\s*$'),
    ('unwrapped compiler cannot run assembler', r'\bcannot execute [‘\x27`]?as\b'),
    ('ABC resub constraint assertion', r'nVarsMax\s*[>]\s*4\s*&&\s*nVarsMax\s*[<]\s*16'),
    ('diagnostic rejected non-project module', r'\bnot-a-project-module\b'),
    ('No such file or directory', r'\bno such file or directory\b'),
    ('Not a directory', r'\bnot a directory\s*$'),
    ('Permission denied', r'\bpermission denied\s*$'),
    ('Command not found', r'(?:^|:\s*)(?:command not found|[^:\r\n]{1,100}: command not found)\s*$'),
    ('Process killed (cause unconfirmed)', r'^\s*killed\s*$|\b(?:sigkill|fatal signal was delivered|'
                                          r'exit(?:ed with)? (?:status|code) 137)\b'),
    ('Command timed out', r'^\s*(?:command|process|operation) (?:timed out|timeout)\b'),
))


@contextmanager
def directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def input_directory(stack, path):
    # Do not resolve user paths or follow even an ancestor symlink. Keep only
    # the current directory descriptor as we walk one component at a time.
    path = Path(path)
    if '..' in path.parts:
        raise ValueError('parent traversal')
    fd = os.open(path.anchor or '.', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:] if path.anchor else path.parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    stack.callback(os.close, fd)
    return fd


@contextmanager
def regular(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('not a private regular file')
        yield fd, info
    finally:
        os.close(fd)


def same_regular(parent, name, info=None):
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return (stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1
            and (info is None or (entry.st_dev, entry.st_ino) == (info.st_dev, info.st_ino)))


def ledger_rows(work, job, now, coverage):
    name = 'state.sqlite3'
    try:
        with ExitStack() as stack:
            root = input_directory(stack, work)
            desk = stack.enter_context(directory('desk', root))
            fd, info = stack.enter_context(regular(desk, name))
            header = os.pread(fd, 100, 0)
            # The desk uses rollback journaling. A read-only SQLite connection
            # can create WAL shared-memory state, so refuse that mode rather
            # than use immutable=1 and silently read a stale snapshot.
            if len(header) != 100 or header[:16] != b'SQLite format 3\x00' or header[18:20] != b'\x01\x01':
                coverage['ledger'] = 'unsupported'
                return []
            for suffix in ('-wal', '-shm'):
                try:
                    os.stat(name + suffix, dir_fd=desk, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                coverage['ledger'] = 'unsupported'
                return []
            # Never ask SQLite to open a journal that we know is unsafe.
            try:
                if not same_regular(desk, name + '-journal'):
                    raise ValueError('unsafe ledger journal')
            except FileNotFoundError:
                pass
            uri = f'file:/proc/self/fd/{desk}/{name}?mode=ro'
            db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0.25)))
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + 0.25
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 2000)
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('PRAGMA trusted_schema=OFF')
            if not same_regular(desk, name, info):
                raise ValueError('ledger changed during open')
            # Keep the table check and narrow projection on one snapshot.
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute('''SELECT name FROM sqlite_schema
                WHERE type='table' AND name IN ('lease','native_dispatch','lead_job','lead_timing')''')}
            if not {'lease', 'native_dispatch', 'lead_job'} <= tables:
                coverage['ledger'] = 'unsupported'
                return []
            if 'lead_timing' in tables:
                checked = 'CASE WHEN j.ready IS NOT NULL THEN t.check_finished_at END'
                timing = 'LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision'
            else:
                checked, timing = 'NULL', ''
            eligible, value = (('n.job=?', job) if job is not None else
                               ('(l.closed IS NULL OR l.expiry>=?)', now - RECENT))
            # Cap candidate trees before looking for duplicate jobs.
            rows = db.execute(f'''WITH picked AS MATERIALIZED (
                SELECT n.rowid AS sequence,n.job,n.session,n.phase AS dispatch,l.gap,l.closed,l.expiry,
                       j.revision,j.phase,j.submitted_at,j.pr,{checked} AS checked_at
                FROM native_dispatch n JOIN lease l ON l.id=n.lease
                JOIN lead_job j ON j.lease=n.lease AND j.run=n.run
                {timing}
                WHERE n.phase IN ('dispatched','stale') AND n.job IS NOT NULL AND {eligible}
                ORDER BY l.closed IS NOT NULL,n.rowid DESC LIMIT ?)
                SELECT picked.*, EXISTS(SELECT 1 FROM native_dispatch other
                    WHERE other.rowid<>picked.sequence AND other.job=picked.job) AS duplicate
                FROM picked ORDER BY closed IS NOT NULL,sequence DESC''', (value, TREES + 1)).fetchall()
            coverage['tree_limit'] = len(rows) > TREES
            coverage['selected'] = min(len(rows), TREES)
            bindings = []
            for row in rows[:TREES]:
                if row['duplicate']:
                    coverage['ambiguous_bindings'] += 1
                    continue
                tree = project(row, now)
                if tree is None or not matches(SESSION, row['session'], 36):
                    coverage['invalid_bindings'] += 1
                    continue
                # A flat JOB.Role.jsonl can also belong to another exact
                # JOB.Role tree. Protect those jobs even outside the current
                # selection; nested specialist directories remain distinct.
                prefix = row['job'] + '.'
                conflicts = db.execute('''SELECT job FROM native_dispatch
                    WHERE session=? AND substr(job,1,?)=? LIMIT ?''',
                    (row['session'], len(prefix), prefix, TREE_ENTRIES + 1)).fetchall()
                flat = None if len(conflicts) > TREE_ENTRIES else {item[0] for item in conflicts}
                bindings.append((row['session'], tree, flat))
            coverage['ledger'] = 'ok'
            return bindings
    except FileNotFoundError:
        coverage['ledger'] = 'missing'
    except (OSError, ValueError, sqlite3.Error):
        coverage['ledger'] = 'unavailable'
    return []


def matches(pattern, value, length):
    return isinstance(value, str) and len(value) <= length and pattern.fullmatch(value) is not None


def seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value < 253402300800


def age(value, now):
    return max(0, int(now - value)) if seconds(value) else None


def project(row, now):
    if not (matches(JOB, row['job'], 160) and matches(GAP, row['gap'], 160)
            and type(row['revision']) is int and row['revision'] >= 0 and seconds(row['expiry'])):
        return None
    return dict(job=row['job'], gap=row['gap'], revision=row['revision'], dispatch=row['dispatch'],
                phase=row['phase'] if row['phase'] in PHASES else 'unknown',
                closed=row['closed'] if row['closed'] is None or row['closed'] in CLOSES else 'unknown',
                expires_in=math.floor(row['expiry'] - now), submitted_age=age(row['submitted_at'], now),
                checked_age=age(row['checked_at'], now),
                pr=row['pr'] if type(row['pr']) is int and row['pr'] > 0 else None, events=[])


def session_names(root, wanted):
    found = {}
    with os.scandir(root) as entries:
        for i, entry in enumerate(entries):
            if i == SESSION_ENTRIES:
                return None
            prefix, sep, suffix = entry.name.rpartition('_')
            if sep and prefix and suffix in wanted:
                # Ambiguous even if one claimant is a symlink or non-directory.
                found[suffix] = None if suffix in found else entry.name
    return found


def specialists(parent, job, blocked):
    if blocked is None:
        return [], True
    prefix, suffix = job + '.', '.jsonl'
    found = []
    with os.scandir(parent) as entries:
        for i, entry in enumerate(entries):
            if i == TREE_ENTRIES:
                # Can't establish a stable ordering in an incomplete listing.
                return [], True
            name = entry.name
            if not (name.startswith(prefix) and name.endswith(suffix)
                    and matches(JOB, name[len(prefix):-len(suffix)], 160)):
                continue
            claimant = name[:-len(suffix)]
            while claimant != job and claimant not in blocked:
                claimant = claimant.rpartition('.')[0]
            if claimant == job:
                found.append(name)
    return found, False


def event_time(row, message):
    raw = row.get('timestamp')
    try:
        if matches(TIMESTAMP, raw, 32):
            stamp = datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(timezone.utc)
        elif type(message.get('timestamp')) in (int, float) and seconds(message['timestamp'] / 1000):
            stamp = datetime.fromtimestamp(message['timestamp'] / 1000, tz=timezone.utc)
        else:
            return None
        return stamp.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    except (ValueError, OSError, OverflowError):
        return None


def markers(content, patterns):
    selected = set()
    for block in content:
        if not isinstance(block, dict) or block.get('type') != 'text' or not isinstance(block.get('text'), str):
            continue
        for line in block['text'].splitlines():
            for label, pattern in patterns:
                if label not in selected and pattern.search(line):
                    selected.add(label)
            if len(selected) == len(patterns):
                break
    # At most three in recognizer priority order; never copy the text.
    return [label for label, _ in patterns if label in selected][:3]


def shell_error_markers(message):
    # Omp persists toolName, isError, and the Bash tool's result details.
    # Never cite a read, task report, or successful shell echo as a failure.
    if message.get('toolName') != 'bash':
        return []
    details = message.get('details')
    details = details if isinstance(details, dict) else {}
    code = details.get('exitCode')
    timed_out = details.get('timedOut') is True
    if not (message.get('isError') is True or timed_out or (type(code) is int and code != 0)):
        return []
    if timed_out:
        return ['Command timed out']
    labels = markers(message['content'], TOOL_RULES)
    if not labels and type(code) is int and code == 137:
        return ['Process killed (cause unconfirmed)']
    return labels


def event(line, owner):
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get('type') != 'message' or not matches(MESSAGE_ID, row.get('id'), 36):
        return None
    message = row.get('message')
    if not isinstance(message, dict) or not isinstance(message.get('content'), list):
        return None
    role = message.get('role')
    if role == 'assistant':
        labels = markers(message['content'], ASSISTANT_RULES)
        speaker, prefix = owner, 'Assistant mentions: '
    elif role == 'toolResult':
        labels = shell_error_markers(message)
        speaker, prefix = 'tool', ''
    else:
        return None
    at = event_time(row, message) if labels else None
    return dict(id=row['id'], speaker=speaker, at=at, text=prefix + '; '.join(labels)) if at is not None else None


def file_events(parent, name, owner, coverage):
    try:
        with regular(parent, name) as (fd, info):
            offset = max(0, info.st_size - TAIL_BYTES)
            data = os.pread(fd, TAIL_BYTES, offset)
    except (OSError, ValueError):
        return
    coverage['files'] += 1
    if offset:
        coverage['tail_limited'] += 1
        data = data.partition(b'\n')[2]
    for line in data.split(b'\n'):
        if line:
            item = event(line, owner)
            if item is not None:
                yield item


def sample_tree(root, session, tree, blocked, coverage):
    job = tree['job']
    try:
        with ExitStack() as stack:
            parent = stack.enter_context(directory(session, root))
            try:
                flat, limited = specialists(parent, job, blocked)
            except OSError:
                flat, limited = [], True
            nested, child = [], None
            try:
                child = stack.enter_context(directory(job, parent))
                nested, child_limited = specialists(child, job, ())
                limited |= child_limited
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                limited = True
            # The lead comes first. If both layouts name the same specialist,
            # use the native nested path and don't count the flat copy again.
            nested_names = set(nested)
            files = [(job + '.jsonl', parent, 'lead')]
            files += sorted((name, child, 'specialist') for name in nested)
            files += sorted((name, parent, 'specialist') for name in flat if name not in nested_names)
            coverage['files_limited'] += int(limited or len(files) > FILES)
            seen = {}
            for name, fd, owner in files[:FILES]:
                for item in file_events(fd, name, owner, coverage):
                    identifier = item['id']
                    # Message IDs are transcript references. Do not pick an
                    # arbitrary attribution for colliding IDs across files.
                    if identifier not in seen:
                        seen[identifier] = item
                    elif seen[identifier] != item:
                        seen[identifier] = None
            tree['events'] = heapq.nlargest(EVENTS, (item for item in seen.values() if item is not None),
                                            key=lambda item: (item['at'], item['id']))[::-1]
    except (OSError, ValueError):
        # A refused/missing session has no readable evidence; never infer it
        # has no owner. No paths or OS error strings leave this process.
        return


def snapshot(work, sessions, job=None, now=None):
    coverage: Coverage = dict(ledger='unavailable', sessions='not_needed', selected=0, files=0,
                              trees_with_files=0, trees_with_events=0, tail_limited=0, files_limited=0,
                              invalid_bindings=0, ambiguous_bindings=0, tree_limit=False)
    bindings = ledger_rows(work, job, time.time() if now is None else now, coverage)
    result = dict(schema=1, coverage=coverage, trees=[tree for _, tree, _ in bindings])
    if not bindings:
        return result
    try:
        with ExitStack() as stack:
            root = input_directory(stack, sessions)
            found = session_names(root, {session for session, _, _ in bindings})
            coverage['sessions'] = 'limited' if found is None else 'ok'
            if found is not None:
                for session, tree, blocked in bindings:
                    if session not in found:
                        continue
                    name = found[session]
                    if name is None:
                        coverage['ambiguous_bindings'] += 1
                        continue
                    count = coverage['files']
                    sample_tree(root, name, tree, blocked, coverage)
                    coverage['trees_with_files'] += int(coverage['files'] > count)
                    coverage['trees_with_events'] += int(bool(tree['events']))
    except FileNotFoundError:
        coverage['sessions'] = 'missing'
    except (OSError, ValueError):
        coverage['sessions'] = 'unavailable'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', required=True, type=Path, help='coordinator .workdir containing the live desk ledger')
    parser.add_argument('--sessions', required=True, type=Path, help='exact Omp project sessions directory')
    parser.add_argument('--job', help='replay one exact native job, including a retained closed job')
    args = parser.parse_args()
    if args.job is not None and not matches(JOB, args.job, 160):
        parser.error('--job must be an exact native job ID')
    print(json.dumps(snapshot(args.work, args.sessions, args.job), separators=(',', ':')))


if __name__ == '__main__':
    main()
