"""Derive one proof path and checker mode from immutable desk assignment data."""
import re
import unicodedata

OUTSIDE = 'lean/PEqualNP/Outside/'
VALUE_TOKEN = '@@VALUE@@'
_VALUE_ID = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
_CLOSE = {'(': ')', '[': ']', '{': '}', '⟨': '⟩', '⦃': '⦄', '⟦': '⟧', '‹': '›'}
_FORBIDDEN_TERMS = frozenset((
    'by by_elab run_tac run_cmd run_elab run_meta native_decide native unsafe implemented_by extern initialize '
    'builtin_initialize macro macro_rules syntax elab elab_rules notation notation3 infix infixl infixr prefix '
    'postfix def theorem lemma example abbrev instance axiom opaque structure class inductive attribute '
    'set_option open import namespace section end mutual deriving simproc dsimproc termination_by decreasing_by '
    'Lean IO EIO BaseIO System reduceBool reduceNat ofReduceBool ofReduceNat evalExpr unsafeIO unsafeBaseIO '
    'unsafeEIO unsafeCast'
).split())


def _plain_term(statement):
    # Mirror the pinned tools/pnp.sh statement guard before giving a lead pasteable Lean.
    flat = statement.replace('\n', ' ')
    if (len(statement) > 20000 or re.search(r'[#"`$«»]|--|/-|-/|@\[|[A-Za-z0-9_]%', flat)
            or any(unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp', 'Co', 'Cs') for c in flat)
            or _FORBIDDEN_TERMS.intersection(re.findall(r"[A-Za-z_][A-Za-z0-9_'!?]*", flat))):
        raise ValueError('value template is not plainly one Lean term')
    stack = []
    for i, char in enumerate(flat):
        if char in _CLOSE:
            stack.append(_CLOSE[char])
        elif char in _CLOSE.values():
            if not stack or stack.pop() != char:
                raise ValueError('value template brackets do not nest')
        elif char == "'" and (i == 0 or not (flat[i - 1].isalnum() or flat[i - 1] in "_'!?")):
            raise ValueError('value template contains a character literal')
    if stack:
        raise ValueError('value template brackets do not close')


def value_receipt_fields(gap):
    """Validate and project the immutable fields of an upstream value row."""
    if not isinstance(gap, dict):
        raise ValueError('expected a posted value row')
    gid = gap.get('id')
    if (gap.get('kind') != 'value' or not isinstance(gid, str) or not _VALUE_ID.fullmatch(gid)
            or any(key in gap for key in ('file', 'module', 'statement', 'value'))):
        raise ValueError('expected a value grant without a concrete file, module or statement')
    form = OUTSIDE + 'V_' + gid[2:].replace('-', '_') + '__k<k>.lean'
    if gap.get('file_form') != form:
        raise ValueError('value file form does not match the gap')
    maximum, holes, template = (gap.get(key) for key in ('value_max', 'value_holes', 'template'))
    if type(maximum) is not int or not 0 <= maximum <= 9999 or type(holes) is not int or not 1 <= holes <= 16:
        raise ValueError('malformed value_max or value_holes')
    if not isinstance(template, str) or not template.strip() or '\0' in template:
        raise ValueError('missing or invalid value template')
    parts = template.split(VALUE_TOKEN)
    if len(parts) != holes + 1 or '@@' in ''.join(parts):
        raise ValueError('template does not contain exactly the posted value holes')
    for i in range(holes):
        before = ' ' if i == 0 and not parts[i] else parts[i][-1:]
        after = ' ' if i == holes - 1 and not parts[i + 1] else parts[i + 1][:1]
        if before not in (' ', '\n', '(') or after not in (' ', '\n', ')'):
            raise ValueError('each value hole must be a whole term')
    _plain_term('0'.join(parts))
    return {key: gap[key] for key in ('kind', 'template', 'value_holes', 'value_max', 'file_form')}


def value_candidate(gap, value):
    """Return the canonical repository path and exact instantiated checker statement."""
    fields = value_receipt_fields(gap)
    if type(value) is not int or not 0 <= value <= fields['value_max']:
        raise ValueError('expected a value from 0 to the posted value_max')
    statement = fields['template'].replace(VALUE_TOKEN, str(value))
    if len(statement) > 20000:
        raise ValueError('instantiated value statement exceeds 20000 characters')
    return fields['file_form'].replace('<k>', str(value)), statement


def value_number(text):
    """Parse the public CLI's canonical ASCII numeral, without leading zeroes."""
    if not re.fullmatch(r'0|[1-9][0-9]{0,3}', text):
        raise ValueError('expected a plain ASCII value numeral from 0 to 9999')
    return int(text)


def search_assignment(receipt):
    """Recognize the documented exact search shape, not a guessed checker kind."""
    gap, lease = receipt['gap'], receipt['lease']
    terms = lease.get('terms')
    shard, count, spec = receipt.get('shard'), receipt.get('shards'), gap.get('shard_spec')
    if shard is None and count is None and spec is None and not (
            isinstance(terms, dict) and terms.get('kind') == 'search'):
        return None
    assigned = (isinstance(spec, str) and bool(spec.strip()) and '\0' not in spec
                or isinstance(spec, (dict, list)) and bool(spec))
    if (gap.get('kind', 'check') != 'check' or type(shard) is not int or type(count) is not int
            or not 0 <= shard < count or not assigned):
        raise ValueError('incomplete search assignment; reconcile before dispatch')
    return {'shard': shard, 'shards': count, 'specification': spec}


def cut_authorized(receipt):
    """Require both the posted reducer door and explicit permission in this lease."""
    gap, lease = receipt['gap'], receipt['lease']
    terms = lease.get('terms')
    return (gap.get('kind', 'check') == 'check' and gap.get('reductions') is True
            and search_assignment(receipt) is None and (lease.get('reductions_open') is True or
                (isinstance(terms, dict) and (terms.get('kind') == 'cut' or terms.get('reductions_open') is True))))


def candidate(receipt, *, cut=None, value=None):
    """Return (path, exact statement, checker mode) for mutually exclusive action selectors."""
    gap = receipt['gap']
    if cut is not None and value is not None:
        raise ValueError('select a cut or a value, not both')
    if gap.get('kind') == 'value' or value is not None:
        if cut is not None:
            raise ValueError('a value step does not authorize a reduction')
        path, statement = value_candidate(gap, value)
        return path, statement, 'check'  # The accepted guard's valueGap uses checker kind check.
    path = gap['file']
    kind = gap.get('kind', 'check')
    if cut is not None:
        if type(cut) is not int or not 1 <= cut <= 999:
            raise ValueError('expected a cut number from 1 to 999')
        if not cut_authorized(receipt):
            raise ValueError('this receipt does not authorize a reduction')
        path = OUTSIDE + 'R_' + gap['id'][2:].replace('-', '_') + f'_{cut}.lean'
        kind = 'reduce'
    return path, gap['statement'], kind


def module_of(path):
    return path.removeprefix('lean/').removesuffix('.lean').replace('/', '.')


def selector_flags(*, cut=None, value=None):
    if cut is not None:
        return ['--cut', str(cut)]
    if value is not None:
        return ['--value', str(value)]
    return []


def value_paths(gap, entries):
    """Yield exact in-range V_ paths for this gap from Git's NUL-separated names."""
    form = gap['file_form']  # Callers have validated the value receipt, before any Git read.
    pattern = re.compile(re.escape(form.encode()).replace(b'<k>', rb'(0|[1-9][0-9]{0,3})'))
    for entry in entries.split(b'\0'):
        if (match := pattern.fullmatch(entry)) and int(match[1]) <= gap['value_max']:
            yield entry.decode('ascii')
