"""Index bounded lexical metadata from exact accepted proof objects, not proofs of reuse."""

from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from select import select
import sqlite3
import subprocess
from time import monotonic

from brief import terms
from frontier_sources import OUTSIDE, REGULAR, SHA, SourceError, is_proof_path, validate_store

ACCEPTED_REF = 'refs/frontier/accepted-main'
CATALOG = 'catalog.sqlite3'
MAX_BLOB = 512 * 1024
MAX_HEADER = 4096
MAX_TOPICS = 24
MAX_LIMIT = 32
MAX_SKIP = 10_000

# Keep a small fixed vocabulary in displayed declarations. Other identifiers are
# consistently alpha-masked, and their search keys are opaque. A rendered shape
# is not Lean source or a reviewed statement; never use it as a theorem excerpt.
DISPLAY = frozenset('''∀ ∃ fun forall exists let in if then else match with
    True False true false Prop Type Nat Int Rat Bool Fin List Array Set Finset
    Fintype Subtype Language SimpleGraph Circuit Gate GateOp SizeDepth
    PEqualNP Defs Mathlib IsMinimalMonoCircuit Monotone2 HasCircuitSize
    FanInTwo NoFourCycle TopForm NestedCover CircuitLowerBounds MetaComplexity
    EdgeOwnership Owns Dep graphFun circuitFun gateAt tableIndex decidable
    Decidable DecidableRel decide and or not xor id length size card ncard
    val mem eval map all testBit'''.split())
VISIBLE_TOPICS = frozenset(word.lower() for word in DISPLAY) | frozenset('clb gct lib meta l r v'.split())
TERM = re.compile(r'[a-z][a-z0-9_]{1,47}')
QUERY_TERM = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,166}')
OPAQUE = re.compile(r'termhash_[0-9a-f]{24}')
GAP = re.compile(r'[lrv]_[a-z0-9_]+')
IDENTIFIER = r'[A-Za-z_][A-Za-z0-9_\'₀-₉]*(?:\.[A-Za-z_][A-Za-z0-9_\'₀-₉]*)*|[Α-Ωα-ω][A-Za-z0-9_\'₀-₉]*'
TOKEN = re.compile(
    rf'(?P<space>[ \t\r\n]+)|(?P<name>{IDENTIFIER})|(?P<number>[0-9]{{1,64}})(?![0-9])'
    r'|(?P<symbol>:=|=>|->|<->|<=|>=|!=|\^\^|[()\[\]{}⦃⦄⟨⟩:,.=<>+*/^%|&~!@_\-'
    r'∀∃¬∧∨→←↔↪↦≤≥≠≡∈∉⊆⊂∪∩∅∑∏×∘⊕⊗∣ℕℤℚℝℂ₀-₉])'
)
SUSPICIOUS = re.compile(r'--|/-|-/|\b(?:by|theorem|lemma|import|namespace|section|end|axiom|def|abbrev|syntax|macro)\b')
DELIMITERS = dict(zip('([{⦃⟨', ')]}⦄⟩'))
BLOCK = re.compile(r'/-|-/')
QUOTED = re.compile(r'["\\]')
SPECIAL = re.compile(r'''
    /- | -- | «
    | (?P<unsupported>(?<![\w'])[A-Za-z_][A-Za-z0-9_]*!" | `\()
    | (?<![\w'])r(?P<raw>\#*)"
    | "
    | (?<![\w'])'(?:\\.[^'\r\n]{0,6}|[^'\\\r\n])'
    | ^[ \t]*(?P<kind>theorem|lemma)[ \t]+
''', re.M | re.X)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS snapshot (
    pin TEXT PRIMARY KEY, counts TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS proof (
    path TEXT NOT NULL, blob TEXT NOT NULL, line INTEGER, declaration TEXT,
    topics TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (path, blob)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS entry (
    pin TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL,
    PRIMARY KEY (pin, path), FOREIGN KEY (pin) REFERENCES snapshot(pin),
    FOREIGN KEY (path, blob) REFERENCES proof(path, blob)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS posting (
    key TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL,
    PRIMARY KEY (key, path, blob), FOREIGN KEY (path, blob) REFERENCES proof(path, blob)
) WITHOUT ROWID;
'''


class CatalogError(ValueError):
    """Redacted catalog error safe for the operator CLI."""


class _Output:
    def __init__(self, stream, deadline):
        self.fd = stream.fileno()
        self.deadline = deadline
        self.pending = b''

    def _read(self, size=32768):
        remaining = self.deadline - monotonic()
        if remaining <= 0 or not select([self.fd], [], [], remaining)[0]:
            raise CatalogError('accepted Git catalog read timed out')
        return os.read(self.fd, size)

    def record(self, sep, limit):
        """One delimited record, b'' if oversized, None at a clean EOF."""
        result = bytearray()
        oversized = False
        while True:
            end = self.pending.find(sep)
            chunk = self.pending if end == -1 else self.pending[:end]
            if len(result) + len(chunk) > limit:
                oversized = True
            if not oversized:
                result.extend(chunk)
            if end != -1:
                self.pending = self.pending[end + 1:]
                return b'' if oversized else bytes(result)
            self.pending = self._read()
            if not self.pending:
                if result or oversized:
                    raise CatalogError('incomplete accepted Git metadata')
                return None

    def exact(self, size):
        result = bytearray(self.pending[:size])
        self.pending = self.pending[size:]
        while len(result) < size:
            chunk = self._read(min(32768, size - len(result)))
            if not chunk:
                raise CatalogError('incomplete accepted Git blob')
            result.extend(chunk)
        return result


@contextmanager
def _git(store, deadline, *args, duplex=False):
    env = dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null',
               XDG_CONFIG_HOME='/dev/null', LC_ALL='C', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL='/dev/null', GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    command = ['git', '--git-dir', str(store), '--literal-pathspecs', *args]
    try:
        with subprocess.Popen(command, env=env, bufsize=0, stdout=subprocess.PIPE,
                              stdin=subprocess.PIPE if duplex else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                assert proc.stdout is not None
                yield proc.stdin, _Output(proc.stdout, deadline)
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.wait(timeout=max(0, deadline - monotonic())):
                    raise CatalogError('accepted Git catalog operation failed')
            finally:
                if proc.poll() is None:
                    proc.kill()
    except (OSError, subprocess.TimeoutExpired):
        raise CatalogError('accepted Git catalog operation failed or timed out') from None


def _one(store, deadline, *args):
    with _git(store, deadline, *args) as (_, source):
        result = source.record(b'\n', 128)
        if source.record(b'\n', 128) is not None:
            raise CatalogError('unexpected accepted Git metadata')
        return result


def _store(root, pin, deadline):
    if not isinstance(pin, str) or SHA.fullmatch(pin) is None or pin == '0' * 40:
        raise CatalogError('pin must be an exact accepted commit SHA')
    store = root / 'main.git'
    try:
        validate_store(store)
    except SourceError as exc:
        raise CatalogError(str(exc)) from None
    tip = _one(store, deadline, 'show-ref', '--verify', '--hash', ACCEPTED_REF)
    if not tip or re.fullmatch(rb'[0-9a-f]{40}', tip) is None:
        raise CatalogError('accepted main checkpoint unavailable')
    if (_one(store, deadline, 'cat-file', '-t', pin) != b'commit'
            or _one(store, deadline, 'cat-file', '-t', tip.decode('ascii')) != b'commit'):
        raise CatalogError('pin and accepted checkpoint must name exact commits')
    try:
        _one(store, deadline, 'merge-base', '--is-ancestor', pin, tip.decode('ascii'))
    except CatalogError:
        raise CatalogError('pin is not a provable ancestor of accepted main') from None
    return store


def _tree(store, deadline, pin, path):
    with _git(store, deadline, 'ls-tree', '-z', '--full-tree', pin, '--', path) as (_, source):
        while (entry := source.record(b'\0', 320)) is not None:
            if not entry:
                continue  # An oversized noncanonical filename cannot qualify.
            metadata, tab, name = entry.partition(b'\t')
            if not tab:
                raise CatalogError('invalid accepted Git tree metadata')
            try:
                name = name.decode('ascii')
            except UnicodeDecodeError:
                continue
            if not is_proof_path(name):
                continue
            mode, kind, oid = metadata.split(b' ')
            blob = oid.decode('ascii')
            if mode in REGULAR:
                if kind != b'blob' or SHA.fullmatch(blob) is None:
                    raise CatalogError('invalid accepted proof blob metadata')
                yield name, blob
            else:
                yield name, None


def _header(pipe, source, action, blob):
    oid = blob.encode('ascii')
    pipe.write(action + b' ' + oid + b'\n')
    fields = (source.record(b'\n', 128) or b'').split(b' ')
    if (len(fields) != 3 or fields[:2] != [oid, b'blob'] or not fields[2].isdigit()
            or len(fields[2]) > 20):
        raise CatalogError('accepted proof blob missing or invalid')
    return int(fields[2])


def _shape(fragment):
    """Return a conservative, alpha-masked header only after a top-level :=."""
    stack, pieces, names = [], [], {}
    pos = 0
    colon = False
    while pos < len(fragment):
        match = TOKEN.match(fragment, pos)
        if not match or SUSPICIOUS.match(fragment, pos):
            return None, 'unsafe_declaration'
        token = match[0]
        pos = match.end()
        if match.lastgroup == 'space':
            continue
        if token == ':=' and not stack:
            if colon and pieces and pieces[-1] != ':':
                return (' '.join(pieces), fragment[:match.start()]), 'lexical'
            return None, 'unsafe_declaration'
        if token == 'let' and not stack:
            # An ungrouped let could make its assignment look like the proof body.
            return None, 'unsafe_declaration'
        if token in DELIMITERS:
            stack.append(DELIMITERS[token])
        elif token in DELIMITERS.values():
            if not stack or stack.pop() != token:
                return None, 'unsafe_declaration'
        elif token == ':' and not stack:
            colon = True
        if match.lastgroup == 'name':
            token = '.'.join(part if part in DISPLAY else names.setdefault(part, f'id{len(names) + 1}')
                             for part in token.split('.'))
        pieces.append(token)
    return None, 'unbounded_declaration'


def _quoted_end(text, start):
    while True:
        match = QUOTED.search(text, start)
        if not match:
            return None
        start = match.end()
        if match[0] == '"':
            return start
        start += 1


def _declaration(path, data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return None, None, (), 'invalid_utf8'
    stem = path[len(OUTSIDE):-5]
    name = 'PEqualNP.Outside.' + stem
    candidates = re.compile(rf'(?:(?:_root_\.)?{re.escape(name)}|{re.escape(stem)})(?=[ \t\r\n:(\[{{⦃])')
    pos = 0
    result = None
    while match := SPECIAL.search(text, pos):
        pos = match.end()
        token = match[0]
        if match['kind']:
            identifier = candidates.match(text, pos)
            if not identifier:
                continue
            if result is not None:
                return None, None, (), 'ambiguous_declaration'
            shape, status = _shape(text[identifier.end():identifier.end() + MAX_HEADER])
            if shape is None:
                result = (None, None, (), status)
            else:
                display, header = shape
                line = text.count('\n', 0, match.start()) + 1
                result = (line, f"{match['kind']} {name} {display}", _term_keys(header), status)
        elif token == '/-':
            depth = 1
            while depth and (boundary := BLOCK.search(text, pos)):
                pos = boundary.end()
                depth += 1 if boundary[0] == '/-' else -1
            if depth:
                return None, None, (), 'unterminated_comment'
        elif token == '--':
            end = text.find('\n', pos)
            pos = end if end >= 0 else len(text)
        elif token == '«' or match['raw'] is not None:
            end_token = '»' if token == '«' else '"' + match['raw']
            end = text.find(end_token, pos)
            if end < 0:
                return None, None, (), 'unterminated_quotation'
            pos = end + len(end_token)
        elif match['unsupported']:
            # Interpolation or syntax quotations may contain newlines and
            # embedded literals. Do not mistake their contents for commands.
            return None, None, (), 'unsupported_quotation'
        elif token == '"':
            end = _quoted_end(text, pos)
            if end is None:
                return None, None, (), 'unterminated_quotation'
            pos = end
    return result or (None, None, (), 'no_declaration')


def _opaque(term):
    return 'termhash_' + sha256(term.encode('ascii')).hexdigest()[:24]


def _term_keys(header):
    safe = {word.lower() for word in terms(header) if TERM.fullmatch(word.lower())}
    known = sorted(safe & VISIBLE_TOPICS)
    other = sorted(_opaque(word) for word in safe - VISIBLE_TOPICS)
    return tuple((known + other)[:MAX_TOPICS])


def _path_keys(path):
    stem = path[len(OUTSIDE):-5].lower()
    mode, body = stem.split('_', 1)
    family = body.split('_', 1)[0]
    keys = {mode, stem, family if family in VISIBLE_TOPICS else _opaque(family)}
    if mode == 'v' and '__k' in stem:
        keys.add(stem.rsplit('__k', 1)[0])
    if mode == 'r' and re.search(r'_\d+$', body) and '_' in body.rsplit('_', 1)[0]:
        keys.add('l_' + body.rsplit('_', 1)[0])
    return keys


def _catalog(root, *, write=False):
    path = root / CATALOG
    if path.is_symlink():
        raise CatalogError('redirected catalog is not allowed')
    if not write and not path.is_file():
        raise CatalogError('catalog is not built; build the requested pin first')
    uri = path.absolute().as_uri() + ('?mode=rwc' if write else '?mode=ro')
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    db.execute('PRAGMA temp_store = MEMORY')
    return closing(db)


def _counts(db, pin):
    row = db.execute('SELECT counts FROM snapshot WHERE pin=?', (pin,)).fetchone()
    return json.loads(row[0]) if row else None


def build(root: Path, pin: str) -> dict:
    """Atomically publish all regular canonical Outside rows at this accepted pin."""
    deadline = monotonic() + 120
    store = _store(root, pin, deadline)
    with _catalog(root, write=True) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute('BEGIN IMMEDIATE')
            if (previous := _counts(db, pin)) is not None:
                return {'pin': pin, 'counts': previous}
            db.execute("INSERT INTO snapshot VALUES (?, '{}')", (pin,))
            statuses = Counter()
            modes = Counter({mode: 0 for mode in 'LRV'})
            with _git(store, deadline, 'cat-file', '--batch-command', duplex=True) as (pipe, source):
                assert pipe is not None
                with closing(_tree(store, deadline, pin, OUTSIDE)) as entries:
                    for path, blob in entries:
                        if blob is None:
                            continue
                        row = db.execute('SELECT status FROM proof WHERE path=? AND blob=?', (path, blob)).fetchone()
                        if row:
                            status = row[0]
                        else:
                            size = _header(pipe, source, b'info', blob)
                            if size > MAX_BLOB:
                                line, declaration, topics, status = None, None, (), 'oversized_blob'
                            else:
                                if _header(pipe, source, b'contents', blob) != size:
                                    raise CatalogError('inconsistent accepted proof blob metadata')
                                data = source.exact(size + 1)
                                if data.pop() != 10:
                                    raise CatalogError('invalid accepted proof blob terminator')
                                line, declaration, topics, status = _declaration(path, data)
                            topics = sorted(_path_keys(path).union(topics))
                            db.execute('INSERT INTO proof VALUES (?, ?, ?, ?, ?, ?)',
                                       (path, blob, line, declaration, json.dumps(topics), status))
                            db.executemany('INSERT INTO posting VALUES (?, ?, ?)',
                                           ((topic, path, blob) for topic in topics))
                        db.execute('INSERT INTO entry VALUES (?, ?, ?)', (pin, path, blob))
                        statuses[status] += 1
                        modes[path[len(OUTSIDE)]] += 1
            total = sum(statuses.values())
            counts = {'total': total, 'declaration': statuses['lexical'],
                      'fallback': total - statuses['lexical'], 'by_kind': dict(modes),
                      'by_status': dict(sorted(statuses.items()))}
            db.execute('UPDATE snapshot SET counts=? WHERE pin=?', (json.dumps(counts), pin))
            return {'pin': pin, 'counts': counts}


def _page_limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise CatalogError(f'limit must be within 1..{MAX_LIMIT}')


def query(root: Path, pin: str, *, term: str = '', after: str = '', limit: int = 8) -> dict:
    """Page by exact path, optionally using an exact typed topic or family key."""
    _page_limit(limit)
    if not isinstance(after, str) or (after and not is_proof_path(after)):
        raise CatalogError('after must be a canonical Outside proof path')
    if not isinstance(term, str) or (term and QUERY_TERM.fullmatch(term) is None):
        raise CatalogError('term must be a single bounded topic or family key')
    deadline = monotonic() + 20
    _store(root, pin, deadline)
    key = term.lower().replace('-', '_')
    if key and key not in VISIBLE_TOPICS and not OPAQUE.fullmatch(key) and not GAP.fullmatch(key):
        key = _opaque(key)
    with _catalog(root) as db:
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        counts = _counts(db, pin)
        if counts is None:
            raise CatalogError('catalog is not built for this pin')
        if key:
            # Force the posting index first; seek onto this key and path, rather
            # than scanning a whole snapshot for a rare term.
            rows = db.execute('SELECT p.* FROM posting t CROSS JOIN entry e CROSS JOIN proof p '
                              'WHERE t.key=? AND t.path>? AND e.pin=? AND e.path=t.path AND e.blob=t.blob '
                              'AND p.path=t.path AND p.blob=t.blob ORDER BY t.path LIMIT ?',
                              (key, after, pin, limit + 1)).fetchall()
        else:
            rows = db.execute('SELECT p.* FROM entry e JOIN proof p USING(path, blob) '
                              'WHERE e.pin=? AND e.path>? ORDER BY e.path LIMIT ?',
                              (pin, after, limit + 1)).fetchall()
        page = [dict(row, topics=json.loads(row['topics'])) for row in rows[:limit]]
        return {'pin': pin, 'counts': counts, 'rows': page,
                'next_after': page[-1]['path'] if len(rows) > limit else None}


def method_candidates(root: Path, pin: str, terms: list[str], target_path: str) -> list[dict]:
    """Return recent lexical leads for an accepted snapshot, not verified transfer routes."""
    if not 1 <= len(terms) <= 3 or any(not QUERY_TERM.fullmatch(term) for term in terms):
        raise CatalogError('expected one to three literal method terms')
    keys = sorted({t.lower() if t.lower() in VISIBLE_TOPICS else _opaque(t.lower()) for t in terms})
    slots = ','.join('?' for _ in keys)
    deadline = monotonic() + 0.5
    _store(root, pin, deadline)
    with _catalog(root) as db:
        db.execute('PRAGMA busy_timeout=100')
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        db.execute('ATTACH DATABASE ? AS frontier', ((root / 'frontier.sqlite3').absolute().as_uri() + '?mode=ro',))
        rows = db.execute(f'''
            SELECT p.path,p.blob,p.declaration
              FROM posting t CROSS JOIN entry e CROSS JOIN proof p
              LEFT JOIN frontier.item i ON i.kind='accepted' AND i.item_key=p.path AND i.current=1
             WHERE t.key IN ({slots}) AND t.path<>? AND e.pin=? AND e.path=t.path AND e.blob=t.blob
               AND p.path=t.path AND p.blob=t.blob AND length(CAST(p.declaration AS BLOB))<=1350
             GROUP BY p.path,p.blob
             ORDER BY count(*) DESC, max(i.seq) DESC, p.path
             LIMIT 8
        ''', (*keys, target_path, pin)).fetchall()
        return [dict(row) for row in rows]


def git_history(root: Path, path: str, pin: str, *, skip: int = 0, limit: int = 8) -> dict:
    """Page first-parent accepted path changes; never follow a rename or print prose."""
    _page_limit(limit)
    if not isinstance(path, str) or not is_proof_path(path):
        raise CatalogError('history requires one exact canonical Outside proof path')
    if type(skip) is not int or not 0 <= skip <= MAX_SKIP:
        raise CatalogError(f'skip must be within 0..{MAX_SKIP}')
    deadline = monotonic() + 20
    store = _store(root, pin, deadline)
    size = min(limit, MAX_SKIP - skip + 1)
    count = size + 1
    commits = []
    with _git(store, deadline, 'log', '--first-parent', '--full-history', '--format=%H',
              '--no-patch', '--no-decorate', '--no-notes', '--no-show-signature',
              f'--skip={skip}', f'--max-count={count}', pin, '--', path) as (_, source):
        while (line := source.record(b'\n', 40)) is not None:
            if len(commits) >= count or re.fullmatch(rb'[0-9a-f]{40}', line) is None:
                raise CatalogError('invalid accepted path history metadata')
            commits.append(line.decode('ascii'))
    rows = []
    for commit in commits[:size]:
        entries = list(_tree(store, deadline, commit, path))
        if len(entries) > 1 or (entries and entries[0][0] != path):
            raise CatalogError('unexpected exact path tree result')
        blob = entries[0][1] if entries else None
        rows.append({'commit': commit, 'blob': blob,
                     'status': 'present' if blob else 'nonregular' if entries else 'absent'})
    more = len(commits) > size
    next_skip = skip + size if more and skip + size <= MAX_SKIP else None
    return {'pin': pin, 'path': path, 'rows': rows, 'next_skip': next_skip,
            'truncated': more and next_skip is None}
