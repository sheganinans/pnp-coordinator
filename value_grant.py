"""Bind pathless desk value templates to the upstream checker's one-file format."""
import re
import subprocess
import tempfile

OUTSIDE = 'lean/PEqualNP/Outside/'
TOKEN = '@@VALUE@@'
NUMERAL = r'(0|[1-9][0-9]{0,3})'
FIELDS = ('id', 'kind', 'template', 'value_holes', 'value_max', 'file_form', 'imports')
GAP = re.compile(r'L-[a-z]+-[0-9]{1,7}')
IMPORT = re.compile(r'PEqualNP(?:\.[A-Za-z][A-Za-z0-9_]*)+')


def _prefix(gap):
    return 'V_' + gap['id'][2:].replace('-', '_') + '__k'


def _pattern(gap):
    return re.escape(_prefix(gap)) + NUMERAL + r'\.lean'


def matches_path(gap_id, path):
    """Recognize an exact value path before a frozen receipt is available."""
    return (isinstance(gap_id, str) and GAP.fullmatch(gap_id) is not None
            and isinstance(path, str)
            and re.fullmatch(re.escape(OUTSIDE) + _pattern({'id': gap_id}), path) is not None)


def validate(gap):
    """Check the raw template, never a statement or path chosen by the worker."""
    if (gap.get('kind') != 'value' or not isinstance(gap.get('id'), str) or not GAP.fullmatch(gap['id'])
            or any(gap.get(key) is not None for key in ('file', 'module', 'statement', 'shard_spec'))
            or gap.get('file_form') != OUTSIDE + _prefix(gap) + '<k>.lean'):
        raise ValueError('invalid pathless value assignment')
    bound, holes, template = (gap.get(key) for key in ('value_max', 'value_holes', 'template'))
    if type(bound) is not int or not 0 <= bound <= 9999 or type(holes) is not int or not 1 <= holes <= 16:
        raise ValueError('invalid value bound or hole count')
    if not isinstance(template, str) or not template.strip() or '\0' in template or len(template) > 20000:
        raise ValueError('invalid value template')
    imports = gap.get('imports')
    if not isinstance(imports, list) or len(imports) > 64 or not all(
            isinstance(name, str) and len(name) <= 192 and IMPORT.fullmatch(name) for name in imports):
        raise ValueError('invalid value import list')
    parts = template.split(TOKEN)
    if len(parts) != holes + 1 or '@@' in ''.join(parts):
        raise ValueError('value template does not match its posted holes')
    for i in range(holes):
        before = ' ' if i == 0 and not parts[i] else parts[i][-1:]
        after = ' ' if i == holes - 1 and not parts[i + 1] else parts[i + 1][:1]
        if before not in (' ', '\n', '(') or after not in (' ', '\n', ')'):
            raise ValueError('value template hole is not a whole term')


def instantiate(gap, basename):
    validate(gap)
    match = re.fullmatch(_pattern(gap), basename) if isinstance(basename, str) else None
    if match is None:
        raise ValueError('candidate basename is not canonical for this value assignment')
    digits = match[1]
    k = int(digits)
    if k > gap['value_max']:
        raise ValueError('candidate value exceeds the posted bound')
    return {**gap, 'kind': 'check', 'value': k, 'file': OUTSIDE + basename,
            'module': 'PEqualNP.Outside.' + basename.removesuffix('.lean'),
            'statement': gap['template'].replace(TOKEN, digits)}


def accepted_path(gap, checkout, ref, *, executable='git', env=None):
    """Find an accepted value for the exact step without buffering the growing corpus."""
    pattern = re.compile((r'100644 (' + re.escape(OUTSIDE) + _pattern(gap) + r')\n').encode('ascii'))
    with tempfile.TemporaryFile() as paths:
        subprocess.run([executable, '-C', checkout, 'ls-tree', '-r', '--full-tree',
                        '--format=%(objectmode) %(path)', ref, '--', OUTSIDE],
                       stdout=paths, stderr=subprocess.DEVNULL, check=True, env=env, timeout=15)
        paths.seek(0)
        for entry in paths:
            if match := pattern.fullmatch(entry):
                return match[1].decode('ascii')
    return None
