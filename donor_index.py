"""Optional declaration hints from one complete, locally accepted Git pin."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import fcntl
from hashlib import sha256
from itertools import islice
import math
import os
from pathlib import Path
import re
from select import PIPE_BUF
import sqlite3
import subprocess
import sys
from threading import Timer
from time import monotonic, sleep


DEFAULT_CHECKOUT = Path('.workdir/proofs')
DEFAULT_INDEX = Path('.workdir/brief-declarations.sqlite3')
ACCEPTED_REF = 'refs/remotes/upstream/main'
OUTSIDE = 'lean/PEqualNP/Outside/'
PROOF_PATH = re.compile(rb'lean/PEqualNP/Outside/L_[a-z0-9_]{1,160}\.lean')
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
STOP = set('''theorem lemma by fun forall exists let have show from in if then else
    match with true false True False Prop Type Nat Int Bool Fin List Set Finset
    PEqualNP Mathlib OfNat ofNat Decidable decide'''.split())
COMMON = set('val card size length mem univ map filter true false eval getD'.split())
IDENT = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
# Capture the same nonempty binder names as the original brief tokenizer, but
# don't backtrack between multiple overlapping runs of whitespace.
BINDERS = re.compile(r"[(⦃{∀∃]\s*([\w'][\w' ]*)(?:[^\S ]\s*)?:")
NUMERAL = re.compile(r"(?<![\w.'#])\d+(?![\w.'])")
HEADER_TOKEN = re.compile(
    rb'(?P<comment>/-|--)|(?P<raw>(?<![\w.])r\#*")|(?P<string>")|(?P<quoted>\xc2\xab)'
    rb"|(?<![\w'\x80-\xff])'(?:\\.|[^'\\\r\n])'"
    rb'|(?P<open>[\[{(]|\xe2\xa6\x83|\xe2\x9f\xa8)|(?P<close>[\]})]|\xe2\xa6\x84|\xe2\x9f\xa9)'
    rb"|(?P<binder>(?<![\w'.\x80-\xff])(?:let|have)(?![\w'\x80-\xff]))|(?P<assign>:=)"
    rb'|(?P<command>^theorem[ \t])',
    re.M,
)
STRING_END = re.compile(rb'"|\\.', re.S)
COMMENT_EDGE = re.compile(rb'/-|-/')
DELIMITER = dict(zip((b'[', b'{', b'(', '⦃'.encode(), '⟨'.encode()),
                     (b']', b'}', b')', '⦄'.encode(), '⟩'.encode())))
THEOREM = re.compile(rb'(?m)^theorem[ \t]+([^\s:({]+)(?=[\s:({])')

BUDGET = 0.100
RESULTS = 3
MAX_QUERY_CHARS = 16_384
MAX_TERMS = 256
MAX_PROBES = 8
POSTINGS_PER_PROBE = 8
ENOUGH_CANDIDATES = 24
POLL_SECONDS = 5
RETRY_SECONDS = 30

SCHEMA = (
    '''CREATE TABLE donor_state_v1 (
           singleton INTEGER PRIMARY KEY CHECK(singleton=1), pin TEXT NOT NULL,
           docs INTEGER NOT NULL CHECK(docs>=0), words INTEGER NOT NULL CHECK(words>=0))''',
    '''CREATE TABLE donor_doc_v1 (
           id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, line INTEGER NOT NULL,
           exact TEXT NOT NULL, shape TEXT)''',
    'CREATE INDEX donor_exact_v1 ON donor_doc_v1(exact,path)',
    'CREATE INDEX donor_shape_v1 ON donor_doc_v1(shape,path) WHERE shape IS NOT NULL',
    "CREATE VIRTUAL TABLE donor_fts_v1 USING fts5(tokens, tokenize='ascii', detail=none, columnsize=0)",
    '''CREATE TABLE donor_df_v1 (
           token TEXT PRIMARY KEY, docs INTEGER NOT NULL CHECK(docs>=0)) WITHOUT ROWID''',
    'CREATE INDEX donor_df_empty_v1 ON donor_df_v1(docs) WHERE docs=0',
)
STATE = 'SELECT pin,docs,words FROM donor_state_v1 WHERE singleton=1'


class _Unavailable(ValueError):
    """An optional build cannot be published, without disclosing source data."""


def terms(text):
    binders = {word for group in BINDERS.findall(text) for word in group.split()}
    names = {match.rsplit('.', 1)[-1] for match in IDENT.findall(text)}
    return {name for name in names - STOP - binders if len(name) >= 3
            and not re.fullmatch(r'[A-Za-z]_?\d+', name)}


def _shape(text):
    # Deliberately lexical. Don't wildcard quoted data, comments, dotted
    # literals, or identifier suffixes. Ignore one balanced outer negation group.
    if any(marker in text for marker in ('"', '`', '/-', '--', '«')):
        return None
    if text.startswith(('¬ (', '¬(')) and text.endswith(')'):
        body = text[text.index('(') + 1:-1]
        depth = 0
        for ch in body:
            depth += (ch == '(') - (ch == ')')
            if depth < 0:
                break
        if depth == 0:
            text = '¬ ' + body.strip()
    shape, count = NUMERAL.subn('#', text)
    return shape if count else None


def _token(term):
    # FTS5 must treat a case-sensitive Lean name (including apostrophes and
    # Unicode) as one token. Hex gives a fixed-width, single ASCII token.
    return sha256(term.encode()).hexdigest()


def _lexical(db, statement, needed, excluded, docs, words, deadline):
    names = terms(statement)
    if not names or len(names) > MAX_TERMS or (len(names) == 1 and names <= COMMON):
        return []
    keys = {_token(name): name for name in names}
    placeholders = ','.join('?' for _ in keys)
    freqs = dict(db.execute(f'SELECT token,docs FROM donor_df_v1 WHERE token IN ({placeholders})', tuple(keys)))
    if any(type(count) is not int or not 0 < count <= docs for count in freqs.values()):
        raise _Unavailable('invalid donor frequencies')
    # Probe rare discriminating names first. FTS5 streams each posting list in
    # rowid order; no global ORDER BY rank, phrase-frequency scans, or unbounded
    # candidate rerank on the grant path.
    probes = sorted(freqs, key=lambda key: (keys[key] in COMMON, freqs[key], keys[key]))
    candidates = set()
    for key in probes[:MAX_PROBES]:
        if monotonic() >= deadline:
            return []
        if len(candidates) >= ENOUGH_CANDIDATES:
            break
        postings = db.execute('SELECT rowid FROM donor_fts_v1 WHERE donor_fts_v1 MATCH ? ORDER BY rowid LIMIT ?',
                              (key, POSTINGS_PER_PROBE + len(excluded)))
        candidates.update(islice((rowid for rowid, in postings if rowid not in excluded), POSTINGS_PER_PROBE))
    if not candidates:
        return []

    weights = {key: math.log1p((docs - count + 0.5) / (count + 0.5)) for key, count in freqs.items()}
    placeholders = ','.join('?' for _ in candidates)
    # Drive rowid lookups from the bounded document ID set, never the FTS table.
    rows = db.execute(f'''SELECT d.path,d.line,f.tokens FROM donor_doc_v1 d CROSS JOIN donor_fts_v1 f
                          WHERE d.id IN ({placeholders}) AND f.rowid=d.id''', tuple(candidates))
    ranked = []
    average = max(1, words / docs)
    for path, line, text in rows:
        if monotonic() >= deadline:
            return []
        if (not isinstance(path, str) or type(line) is not int
                or not isinstance(text, str) or len(text) > MAX_TERMS * 65):
            raise _Unavailable('invalid donor posting')
        tokens = text.split()
        shared = sorted((key for key in tokens if key in weights), key=lambda key: (-weights[key], keys[key]))
        if not shared or (len(shared) == 1 and keys[shared[0]] in COMMON):
            continue
        # BM25 with binary term frequencies, based on complete indexed corpus
        # statistics. Ranking is exact only within the small candidate pool.
        score = math.fsum(weights[key] for key in shared) / (1 + 1.2 * (0.25 + 0.75 * len(tokens) / average))
        why = 'shared names: ' + ', '.join(keys[key] for key in shared[:5])
        ranked.append((-score, path, line, why[:160]))
    return [(path, line, why) for _, path, line, why in sorted(ranked)[:needed]]


def lookup(index: Path, pin: str, statement: str, target_path: str) -> list[tuple[str, int, str]]:
    """Return up to three hints, or none for an unavailable exact snapshot."""
    deadline = monotonic() + BUDGET
    if not OID.fullmatch(pin) or len(statement) > MAX_QUERY_CHARS:
        return []
    try:
        if not index.is_file():
            return []
        uri = index.absolute().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 100)
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('BEGIN')  # All tiers read the same committed view as the pin.
            state = db.execute(STATE).fetchone()
            if state is None or state[0] != pin or monotonic() >= deadline:
                return []
            _, docs, words = state
            if type(docs) is not int or type(words) is not int or min(docs, words) < 0:
                return []
            exact = ' '.join(statement.split())
            selected = list(db.execute(
                '''SELECT path,line,'same whitespace-normalized statement text' FROM donor_doc_v1
                   INDEXED BY donor_exact_v1 WHERE exact=? AND path<>? ORDER BY path LIMIT ?''',
                (exact, target_path, RESULTS)))
            if monotonic() >= deadline:
                return []
            if len(selected) < RESULTS and (shape := _shape(exact)) is not None:
                already = {path for path, _, _ in selected}
                selected.extend(row for row in db.execute(
                    '''SELECT path,line,'same declaration shape with different numeric parameters'
                       FROM donor_doc_v1 INDEXED BY donor_shape_v1 WHERE shape=? AND path<>?
                       ORDER BY path LIMIT ?''', (shape, target_path, RESULTS)) if row[0] not in already)
                del selected[RESULTS:]
            if len(selected) < RESULTS and docs and monotonic() < deadline:
                excluded = {row[0] for row in db.execute('SELECT id FROM donor_doc_v1 WHERE path=?', (target_path,))}
                for path, _, _ in selected:
                    row = db.execute('SELECT id FROM donor_doc_v1 WHERE path=?', (path,)).fetchone()
                    if row is None:
                        return []
                    excluded.add(row[0])
                selected.extend(_lexical(db, statement, RESULTS - len(selected), excluded, docs, words, deadline))
            if any(not isinstance(path, str) or not PROOF_PATH.fullmatch(path.encode('ascii'))
                   or type(line) is not int or line <= 0 or path == target_path for path, line, _ in selected):
                return []
    except (sqlite3.Error, OSError, ValueError):
        return []
    return selected if monotonic() < deadline else []


def _header_end(data, start):
    """Find the outer proof assignment, not one inside a binding or quotation."""
    pos = start
    delimiters = []
    binders = 0
    while token := HEADER_TOKEN.search(data, pos):
        pos = token.end()
        kind = token.lastgroup
        if kind == 'assign':
            if not delimiters:
                if not binders:
                    return token.start()
                binders -= 1
        elif kind == 'open':
            delimiters.append(DELIMITER[token[0]])
        elif kind == 'close':
            if not delimiters or delimiters.pop() != token[0]:
                return None
        elif kind == 'binder' and not delimiters:
            binders += 1
        elif kind == 'command':
            return None
        elif kind == 'comment':
            if token[0] == b'--':
                pos = data.find(b'\n', pos)
                if pos == -1:
                    return None
            else:
                depth = 1
                while depth and (edge := COMMENT_EDGE.search(data, pos)):
                    pos = edge.end()
                    depth += 1 if edge[0] == b'/-' else -1
                if depth:
                    return None
        elif kind in ('raw', 'quoted'):
            end = b'"' + token[0][1:-1] if kind == 'raw' else '»'.encode()
            pos = data.find(end, pos)
            if pos == -1:
                return None
            pos += len(end)
        elif kind == 'string':
            while edge := STRING_END.search(data, pos):
                pos = edge.end()
                if edge[0] == b'"':
                    break
            else:
                return None
    return None


def _declaration(path, data):
    # Keep canonical theorem matching. Header extraction remains lexical, not
    # a Lean parser, but stops before either a tactic or direct-term proof.
    name = path.removeprefix('lean/').removesuffix('.lean').replace('/', '.').encode()
    for match in THEOREM.finditer(data):
        if match[1] != name:
            continue
        start = match.end()
        end = _header_end(data, start)
        if end is not None:
            signature = data[start:end].strip().removeprefix(b':').decode('utf-8', errors='replace')
            return 1 + data.count(b'\n', 0, match.start()), signature
        break
    return None


def _git(checkout):
    env = dict(PATH=os.environ.get('PATH', os.defpath), LC_ALL='C', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL='/dev/null', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1',
               GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    return ['git', '-C', str(checkout), '--literal-pathspecs'], env


def _run(git, env, *args, timeout=30):
    return subprocess.run(git + list(args), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)


def _records(data):
    start = 0
    while start < len(data):
        end = data.find(b'\0', start)
        if end == -1:
            raise _Unavailable('incomplete accepted Git metadata')
        yield data[start:end]
        start = end + 1


def _changes(data, *, delta):
    records = _records(data)
    for entry in records:
        if delta:
            header, path = entry, next(records, None)
            if path is None:
                raise _Unavailable('incomplete accepted Git delta')
        else:
            header, tab, path = entry.partition(b'\t')
            if not tab:
                raise _Unavailable('invalid accepted Git tree metadata')
        if not PROOF_PATH.fullmatch(path):
            continue
        parts = header.split()
        if delta and len(parts) == 5 and parts[0].startswith(b':'):
            mode, oid = parts[1], parts[3]
        elif not delta and len(parts) == 3 and (parts[0] != b'100644' or parts[1] == b'blob'):
            mode, oid = parts[0], parts[2]
        else:
            raise _Unavailable('invalid accepted Git proof metadata')
        if mode != b'100644':
            if delta:
                yield path.decode('ascii'), None
            continue
        if not OID.fullmatch(oid.decode('ascii')):
            raise _Unavailable('invalid accepted Git blob ID')
        yield path.decode('ascii'), oid


def _blobs(git, env, changes):
    # Small batches fit in an empty stdin pipe even when a large proof fills
    # stdout before Git can read the next request. Only one body is in memory.
    with subprocess.Popen(git + ['cat-file', '--batch'], env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        watchdog = Timer(600, proc.kill)
        watchdog.start()
        try:
            while batch := list(islice(changes, min(32, PIPE_BUF // 65))):
                request = b''.join(oid + b'\n' for _, oid in batch if oid is not None)
                proc.stdin.write(request)
                proc.stdin.flush()
                for path, oid in batch:
                    if oid is None:
                        yield path, None
                        continue
                    fields = proc.stdout.readline(128).split()
                    if len(fields) != 3 or fields[:2] != [oid, b'blob'] or not fields[2].isdigit():
                        raise _Unavailable('accepted proof blob missing locally')
                    size = int(fields[2])
                    data = proc.stdout.read(size)
                    if len(data) != size or proc.stdout.read(1) != b'\n':
                        raise _Unavailable('incomplete accepted proof blob')
                    declaration = _declaration(path, data)
                    del data
                    yield path, declaration
            proc.stdin.close()
            if proc.wait():
                raise _Unavailable('accepted proof blob read failed or timed out')
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            watchdog.join()


def _apply(db, blobs, delta, docs, words):
    freq = Counter()
    for path, declaration in blobs:
        if delta:
            old = db.execute('''SELECT d.id,f.tokens FROM donor_doc_v1 d LEFT JOIN donor_fts_v1 f ON f.rowid=d.id
                                WHERE d.path=?''', (path,)).fetchone()
            if old is not None:
                rowid, text = old
                if not isinstance(text, str):
                    raise _Unavailable('incomplete prior donor posting')
                keys = text.split()
                freq.subtract(keys)
                docs -= 1
                words -= len(keys)
                db.execute('DELETE FROM donor_fts_v1 WHERE rowid=?', (rowid,))
                db.execute('DELETE FROM donor_doc_v1 WHERE id=?', (rowid,))
        if declaration is not None:
            line, signature = declaration
            exact = ' '.join(signature.split())
            keys = [_token(name) for name in sorted(terms(signature))[:MAX_TERMS]]
            cursor = db.execute('INSERT INTO donor_doc_v1(path,line,exact,shape) VALUES(?,?,?,?)',
                                (path, line, exact, _shape(exact)))
            db.execute('INSERT INTO donor_fts_v1(rowid,tokens) VALUES(?,?)', (cursor.lastrowid, ' '.join(keys)))
            freq.update(keys)
            docs += 1
            words += len(keys)
    db.executemany('''INSERT INTO donor_df_v1 VALUES(?,?) ON CONFLICT(token) DO UPDATE SET docs=docs+excluded.docs''',
                   ((key, count) for key, count in freq.items() if count > 0))
    decrements = [(count, key) for key, count in freq.items() if count < 0]
    if db.executemany('UPDATE donor_df_v1 SET docs=docs+? WHERE token=?', decrements).rowcount != len(decrements):
        raise _Unavailable('incomplete prior donor frequencies')
    db.execute('DELETE FROM donor_df_v1 WHERE docs=0')
    return docs, words


def _build(checkout, index):
    git, env = _git(checkout)
    resolved = _run(git, env, 'rev-parse', '--verify', '--end-of-options', ACCEPTED_REF + '^{commit}', timeout=5)
    pin = resolved.stdout.decode('ascii').strip()
    if resolved.returncode or not OID.fullmatch(pin):
        raise _Unavailable('local accepted main is unavailable')
    with closing(sqlite3.connect(index, timeout=0)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='donor_state_v1'").fetchone()
        previous = db.execute(STATE).fetchone() if exists else None
        delta = False
        found = None
        docs = words = 0
        if previous is not None:
            old, docs, words = previous
            if (not isinstance(old, str) or not OID.fullmatch(old)
                    or type(docs) is not int or type(words) is not int or min(docs, words) < 0):
                raise _Unavailable('invalid previous donor checkpoint')
            if old == pin:
                return pin, False
            found = _run(git, env, 'diff-tree', '-r', '--raw', '--no-abbrev', '--no-commit-id',
                         '--no-renames', '--no-ext-diff', '--no-textconv', '-z', old, pin, '--', OUTSIDE)
            # An old object/tree can be pruned after an upstream rewrite. A
            # complete fresh tree is safe instead; readers still see one pin.
            delta = found.returncode == 0
        if found is None or not delta:
            found = _run(git, env, 'ls-tree', '-rz', '--full-tree', pin, '--', OUTSIDE)
            docs = words = 0
            if found.returncode:
                raise _Unavailable('cannot read accepted tree locally')
        if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
            raise _Unavailable('donor database cannot use WAL')
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not exists:
                for ddl in SCHEMA:
                    db.execute(ddl)
            elif not delta:
                db.execute('DELETE FROM donor_fts_v1')
                db.execute('DELETE FROM donor_doc_v1')
                db.execute('DELETE FROM donor_df_v1')
            with closing(_blobs(git, env, _changes(found.stdout, delta=delta))) as blobs:
                docs, words = _apply(db, blobs, delta, docs, words)
            db.execute('INSERT OR REPLACE INTO donor_state_v1 VALUES(1,?,?,?)', (pin, docs, words))
        return pin, True


@contextmanager
def _builder_lock(index):
    index.parent.mkdir(parents=True, exist_ok=True)
    with index.with_name(index.name + '.lock').open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Unavailable('another donor index builder owns the lock') from None
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('build', 'watch'))
    parser.add_argument('--checkout', type=Path, default=DEFAULT_CHECKOUT)
    parser.add_argument('--index', type=Path, default=DEFAULT_INDEX)
    args = parser.parse_args()
    expected = (OSError, sqlite3.Error, ValueError, subprocess.TimeoutExpired)
    try:
        index = args.index.resolve()
        with _builder_lock(index):
            last_error = None
            while True:
                try:
                    pin, updated = _build(args.checkout, index)
                except expected as error:
                    message = f'donor index unavailable: {error}'
                    if message != last_error:
                        print(message, file=sys.stderr, flush=True)
                    last_error = message
                    if args.command == 'build':
                        return 1
                    sleep(RETRY_SECONDS)
                else:
                    if updated or args.command == 'build':
                        print(pin, flush=True)
                    if args.command == 'build':
                        return 0
                    last_error = None
                    sleep(POLL_SECONDS)
    except expected as error:
        print(f'donor index unavailable: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
