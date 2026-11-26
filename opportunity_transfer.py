"""Find narrow reuse premises from accepted Git, never from a proof family or PR."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import subprocess
from time import monotonic

import _upstream_controls as upstream
from brief import OUTSIDE, _declaration, only_core_imports
from frontier_grants import MODULE, PIN, valid_gap

_MAX_STATEMENT = 6000
_MAX_BLOB = 512 * 1024
_MAX_CANDIDATES = 12
_NAME = r"[A-Za-z_Α-Ωα-ω][A-Za-z0-9_'₀-₉]*"
_IDENT = re.compile(_NAME)
_TOKEN = re.compile(
    rf"{_NAME}(?:\.(?:{_NAME}|[0-9]+))*|[0-9]+|[()\[\]:,=<>+*/^%×≤≥≠∈∉⊆¬∧∨→↔∀∃ℕℤ-]"
)
_GLOBALS = frozenset('PEqualNP True False true false Nat Int Bool Fin List Set Finset Prod '
                     'Option And Or Not Eq Ne Iff Decidable decide id ℕ ℤ'.split())
_UNBINDABLE = _GLOBALS | frozenset('by let fun forall exists match with if then else have show from in do '
                                  'where theorem lemma import namespace section end axiom def open _'.split())
_PATH = re.compile(re.escape(OUTSIDE) + r'L_[a-z0-9_]{1,160}\.lean')
_PREFIX = re.compile(rf'(?:[ \t]*(?:import[ \t]+{MODULE.pattern}[ \t]*|--[^\r\n]*)?\r?\n)*')
_IMPORT = re.compile(rf'^[ \t]*import[ \t]+({MODULE.pattern})[ \t]*\r?$', re.M)
_LAYOUT = re.compile(r'[ \r\n\t]+')


def _groups(tokens):
    opens = {'(': ')', '[': ']'}
    stack, groups = [], {}
    for index, token in enumerate(tokens):
        if token in opens:
            stack.append((token, index))
            if len(stack) > 32:
                return None
        elif token in opens.values():
            if not stack:
                return None
            opener, begin = stack.pop()
            if opens[opener] != token:
                return None
            groups[begin] = index
    return None if stack else groups


def _top(groups, start, end):
    while start < end:
        yield start
        start = groups.get(start, start) + 1


def _closed(tokens, groups, start, end, locals_, *, list_items=False, depth=0):
    # Recognize names in a small term subset. Accepted Lean, not this scanner,
    # is the authority for parsing the matched proposition.
    if start >= end or depth > 32:
        return False
    nested = depth + 1
    while start < end:
        token = tokens[start]
        if token in ('∀', '∃'):
            if list_items:
                return False
            colon = start + 1
            while colon < end and _IDENT.fullmatch(tokens[colon]):
                colon += 1
            names = tokens[start + 1:colon]
            if (not names or colon == end or tokens[colon] != ':'
                    or any(n in _UNBINDABLE or n in locals_ for n in names)
                    or len(names) != len(set(names))):
                return False
            comma = next((i for i in _top(groups, colon + 1, end) if tokens[i] == ','), end)
            return (_closed(tokens, groups, colon + 1, comma, locals_, depth=nested)
                    and _closed(tokens, groups, comma + 1, end, locals_.union(names), depth=nested))
        if token in ('(', '['):
            close = groups[start]
            if ((token != '[' or close != start + 1)
                    and not _closed(tokens, groups, start + 1, close, locals_,
                                    list_items=token == '[', depth=nested)):
                return False
            start = close
        elif token == ',' and not list_items:
            return False
        elif _IDENT.match(token):
            root = token.split('.', 1)[0]
            if root not in _GLOBALS and root not in locals_:
                return False
        start += 1
    return True


def _list_bound(text, matches, tokens, groups):
    # One closed existential at the root (optionally syntactically negated).
    # A plain conjunction operand is crucial: a matching bound in an antecedent,
    # disjunction, or nested binder does not justify this rule.
    begin, end = 0, len(tokens)
    while tokens[begin] == '(' and groups.get(begin) == end - 1:
        begin, end = begin + 1, end - 1
    negative = tokens[begin] == '¬'
    if negative:
        begin += 1
        if begin == end or tokens[begin] != '(' or groups.get(begin) != end - 1:
            return None
        begin, end = begin + 1, end - 1
    if end - begin < 10 or tokens[begin] != '∃' or tokens[begin + 2:begin + 4] != [':', 'List']:
        return None
    binder = tokens[begin + 1]
    comma = next((i for i in _top(groups, begin + 4, end) if tokens[i] == ','), end)
    # Require an applied List with a single named or parenthesized type operand.
    # No type ascription, product, or arrow at the List application level.
    type_arg = begin + 4
    if (type_arg >= comma or groups.get(type_arg, type_arg) != comma - 1
            or (tokens[type_arg] != '(' and tokens[type_arg] not in _GLOBALS
                and not tokens[type_arg].startswith('PEqualNP.'))):
        return None
    start = comma + 1
    if start < end and tokens[start] == '(' and groups.get(start) == end - 1:
        start, end = start + 1, end - 1
    top = list(_top(groups, start, end))
    if any(tokens[i] in {'→', '↔', '∨', '∀', '∃', ':', ','} for i in top):
        return None
    conjunctions = [i for i in top if tokens[i] == '∧']
    if not conjunctions:
        return None
    for left, right in ((start, conjunctions[0]), (conjunctions[-1] + 1, end)):
        if (right - left == 3 and tokens[left:right - 1] == [f'{binder}.length', '≤']
                and re.fullmatch(r'0|[1-9][0-9]{0,8}', tokens[right - 1])):
            m = matches[right - 1]
            return text[:m.start()], text[m.end():], negative, int(m[0])
    return None


def _statement(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= _MAX_STATEMENT or len(raw.encode()) > _MAX_STATEMENT:
        return None
    # Do not split unrecognized compound operators into tokens: their
    # precedence could change which connective actually contains the bound.
    if ':=' in raw or re.search(r'[=<>+*/^%-]{2}', raw):
        return None
    text = _LAYOUT.sub(' ', raw).strip(' ')
    matches = list(_TOKEN.finditer(text))
    pos = 0
    for m in matches:
        if text[pos:m.start()].strip(' '):
            return None
        pos = m.end()
    if not matches or pos != len(text):
        return None
    tokens = [m[0] for m in matches]
    groups = _groups(tokens)
    if groups is None or not _closed(tokens, groups, 0, len(tokens), frozenset()):
        return None
    return text, _list_bound(text, matches, tokens, groups)


def _pattern(text):
    return text.replace(' ', '').replace('\\', '\\\\').replace('_', '\\_').replace('%', '\\%')


def _candidates(work, target, shape):
    # The preparation cache has no signature index. One time-limited SQLite
    # pass over bounded headers only; never warm the cache or scan the Git tree.
    pattern = _pattern(target) if shape is None else _pattern(shape[0]) + '%' + _pattern(shape[1])
    deadline = monotonic() + 0.25
    uri = (work / 'brief-declarations.sqlite3').absolute().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
        rows = db.execute('''SELECT path, blob, signature FROM declaration_v1
            WHERE length(path) <= 200 AND length(blob) = 40
            AND length(CAST(signature AS BLOB)) BETWEEN 1 AND ?
            AND replace(replace(replace(replace(signature, ' ', ''), char(9), ''),
                                char(10), ''), char(13), '') LIKE ? ESCAPE '\\'
            ORDER BY path LIMIT ?''', (_MAX_STATEMENT, pattern, _MAX_CANDIDATES)).fetchall()
    return [(path, blob.decode('ascii'), signature) for path, blob, signature in rows
            if isinstance(path, str) and _PATH.fullmatch(path) and isinstance(blob, bytes)
            and re.fullmatch(rb'[a-f0-9]{40}', blob)]


def _read_statement(base, path, blob, imports, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        return None
    size = upstream._git(base, 'cat-file', '-s', blob, timeout=remaining).strip()
    if not size.isdigit() or len(size) > 6 or int(size) > _MAX_BLOB:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        return None
    data = upstream._git(base, 'cat-file', 'blob', blob, timeout=remaining)
    if len(data) != int(size):
        return None
    head = data[:_MAX_STATEMENT * 3].decode('utf-8', errors='replace')
    module = path.removeprefix('lean/').removesuffix('.lean').replace('/', '.')
    header = re.match(rf'(?P<prefix>{_PREFIX.pattern})theorem[ \t]+{re.escape(module)}[ \t]*:', head)
    if not header or _IMPORT.findall(header['prefix']) != imports:
        return None
    declaration = _declaration(path, data)
    return _statement(declaration[1]) if declaration is not None else None


def find_route(work: Path, pin: str, target: dict) -> dict | None:
    """Return bounded advisory evidence at an already trusted accepted pin."""
    if not isinstance(target, dict) or target.get('kind') != 'check':
        return None
    gap = target.get('id')
    if (not isinstance(pin, str) or not PIN.fullmatch(pin) or pin == '0' * 40
            or not isinstance(gap, str) or not valid_gap(gap)):
        return None
    stem = gap.replace('-', '_')
    path = f'{OUTSIDE}{stem}.lean'
    imports = target.get('imports')
    if (target.get('file') != path or target.get('module') != f'PEqualNP.Outside.{stem}'
            or not isinstance(imports, list) or len(imports) > 64
            or any(not isinstance(i, str) or len(i) > 128 or not MODULE.fullmatch(i) for i in imports)
            or not only_core_imports(imports)):
        return None
    try:
        parsed = _statement(target.get('statement'))
        if parsed is None or (base := upstream._base(work)) is None:
            return None
        text, shape = parsed
        rows = _candidates(work, text, shape)
        if not rows:
            return None
        deadline = monotonic() + 2
        blobs = upstream.pinned_proof_blobs(work, pin, [path, *(row[0] for row in rows)])
        if path in blobs:
            return None
        candidates = []
        for source, blob, signature in rows:
            if blobs.get(source) != blob:
                continue
            cached = _statement(signature)
            if cached is None:
                continue
            if cached[0] == text:
                route = {'path': source, 'blob': blob, 'rule': 'exact',
                         'premise': 'Check that the accepted theorem elaborates to the exact posted proposition.'}
            else:
                source_shape = cached[1]
                if shape is None or source_shape is None or source_shape[:3] != shape[:3]:
                    continue
                negative, target_bound = shape[2:]
                source_bound = source_shape[3]
                if not (source_bound > target_bound if negative else source_bound < target_bound):
                    continue
                premise = ('Restrict the same witness promise to the smaller target bound before applying the exclusion.'
                           if negative else 'Keep the accepted witness and its promise; weaken only its Nat length bound.')
                route = {'path': source, 'blob': blob, 'rule': 'monotone-list-length',
                         'premise': premise, 'source_bound': source_bound}
            candidates.append((route, cached))
        # Prefer an exact match, but only the actual Git header can establish it.
        for route, cached in sorted(candidates, key=lambda x: x[0]['rule'] != 'exact'):
            if _read_statement(base, route['path'], route['blob'], imports, deadline) == cached:
                return route
        return None
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return None
