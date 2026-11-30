"""Advisory lookup for the exact six-input Table 2 implication.

The type matcher and orbit enumeration follow Lead's offline tool (a931ed77).
A table match is not a Lean proof or a certification of circuit transport.
"""

from dataclasses import dataclass
from hashlib import sha1
from itertools import permutations
import os
import re
import subprocess
from time import monotonic

N = 6
ROWS = 1 << N
IDENTITY = tuple(range(N))
MASK = (1 << ROWS) - 1
SHA = re.compile(r'[0-9a-f]{40}')
WORD = r'([0-9]{1,20}|\([0-9]{1,10} \* 2 \^ 32 \+ [0-9]{1,10}\))'
INDEX = '(∑ i : Fin 6, if x i then 2 ^ (i : ℕ) else 0)'
PREFIX = '∀ s : ℕ, PEqualNP.MetaComplexity.HasCircuitSize 6 (fun x : Fin 6 → Bool => Nat.testBit '
MIDDLE = (
    ') s → ∃ C : PEqualNP.CircuitLowerBounds.Circuit, PEqualNP.MetaComplexity.Monotone2 C '
    '∧ C.size ≤ s ∧ ∀ x : Fin 6 → Bool, C.eval (List.ofFn x) = Nat.testBit '
)
TYPE = re.compile(re.escape(PREFIX) + WORD + ' ' + re.escape(INDEX + MIDDLE) + WORD + ' ' + re.escape(INDEX))

OUTSIDE = 'lean/PEqualNP/Outside/'
ANCHORS = {
    'lean/PEqualNP/Defs.lean': '99ff8724f092416beffddc927bdb6c4183ccdfec',
    'lean/PEqualNP/Defs/CircuitLowerBounds.lean': '28def87577cee2426f3336fbb578d87ab386ad61',
    'lean/PEqualNP/Defs/MetaComplexity.lean': 'ba015c00b8696d21db411449e61f21f083b84789',
}
TRANSFER = (OUTSIDE + 'L_meta_84589.lean', '83314305670cb9f2bfe48a2f7b0dfdaccb1697e4')
_GIT_SECONDS = 0.25


@dataclass(frozen=True)
class _Donor:
    path: str
    blob: str
    line: int
    word: int
    route: str


# These exact accepted blobs and definition anchors were reviewed at 1c75d572ecc204fea556e70678621d07c5d78975.
# The worker's own pin must contain the same objects; the review pin is not a fallback.
_DONORS = (
    _Donor(OUTSIDE + 'L_meta_41850.lean', 'cc8e8ac0cfd6c7aa70923cc357a2efc41a949568',
           4422, (4276677320 << 32) | 4209551496,
           '`solve` (line 4392) uses the premise circuit if there is no NOT; otherwise its checked '
           '`iroot`/`iroot_pos` bounds pay for the 13-gate `witness` (line 4381).'),
    _Donor(OUTSIDE + 'L_meta_49105.lean', 'a704279e0f351e0b9f0ebcf2f5475045c32b1bb4',
           5571, (4008372904 << 32) | 3936921728,
           '`table2_of_lower` (line 1569) uses the premise circuit if there is no NOT; otherwise the '
           'checked `low_root` bound of 13 on binary gates pays for the 14-gate `wit` (line 5564).'),
)

_WIRE_PREMISE = (
    'A self, forward, or out-of-range wire reads `false` via `getD`; `Monotone2` constrains '
    'gate operations and fan-in, not wire validity. An AND/OR swap alone is not a duality proof.'
)


def _decode(text):
    if text.startswith('('):
        hi, lo = map(int, text[1:-1].split(' * 2 ^ 32 + '))
        return (hi << 32) | lo if hi < 1 << 32 and lo < 1 << 32 else None
    value = int(text)
    return value if value <= MASK else None


def _word(statement):
    if len(statement) > 4096:
        return None
    text = ' '.join(statement.split())
    if text.startswith('(') and text.endswith(')'):
        text = text[1:-1].strip()
    match = TYPE.fullmatch(text)
    if match:
        left, right = map(_decode, match.groups())
        if left is not None and left == right:
            return left
    return None


@dataclass(frozen=True)
class Transform:
    target_to_donor: tuple[int, ...]
    donor_to_target: tuple[int, ...]
    dual: bool


def _orbit(target, wanted):
    # A donor row's bit i moves to bit donor_to_target[i] of the target row.
    matches = {}
    dual_target = MASK ^ int(f'{target:0{ROWS}b}'[::-1], 2)
    for donor_to_target in permutations(range(N)):
        rows = [0] * ROWS
        word, dual = target & 1, dual_target & 1
        for row in range(1, ROWS):
            bit = row & -row
            mapped = rows[row] = rows[row ^ bit] | (1 << donor_to_target[bit.bit_length() - 1])
            word |= ((target >> mapped) & 1) << row
            dual |= ((dual_target >> mapped) & 1) << row
        # Prefer no duality when both work, then lexicographic donor-to-target.
        for candidate, use_dual in ((word, False), (dual, True)):
            if candidate not in wanted:
                continue
            previous = matches.get(candidate)
            if previous is None or (previous.dual and not use_dual):
                target_to_donor = tuple(donor_to_target.index(i) for i in range(N))
                matches[candidate] = Transform(target_to_donor, donor_to_target, use_dual)
    return matches


def _replay(target, donor, transform):
    forward, inverse, dual = transform.target_to_donor, transform.donor_to_target, transform.dual
    if sorted(forward) != list(range(N)) or sorted(inverse) != list(range(N)):
        return False
    if any(inverse[j] != i for i, j in enumerate(forward)):
        return False
    complement = ROWS - 1 if dual else 0

    def mapped(row, permutation):
        return sum(((row >> i) & 1) << j for i, j in enumerate(permutation))

    for row in range(ROWS):
        p, q = mapped(row ^ complement, forward), mapped(row ^ complement, inverse)
        if (((target >> row) ^ (donor >> p)) & 1) != dual:
            return False
        if (((donor >> row) ^ (target >> q)) & 1) != dual:
            return False
    return True


def _checked_sources(checkout, pin, candidates, declaration):
    """Resolve only reviewed paths at the worker pin; skip absent or changed evidence."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_NO_REPLACE_OBJECTS='1',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    git = ['git', '-C', str(checkout), '--literal-pathspecs']
    deadline = monotonic() + _GIT_SECONDS

    def local(args, stdin=None):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return b''
        try:
            return subprocess.run(git + args, input=stdin, capture_output=True, env=env, check=True,
                                  timeout=remaining).stdout
        except (OSError, subprocess.SubprocessError):
            return b''

    paths = [*ANCHORS, *(source.path for source, _ in candidates), TRANSFER[0]]
    tree = local(['ls-tree', '-z', '--full-tree', pin, '--', *paths])
    entries = set(tree.split(b'\0'))

    def has(path, blob):
        return f'100644 blob {blob}\t{path}'.encode('ascii') in entries

    if not all(has(path, blob) for path, blob in ANCHORS.items()):
        return
    selected = [(source, transform) for source, transform in candidates if has(source.path, source.blob)]
    if not selected:
        return
    blobs = [*ANCHORS.values(), *(source.blob for source, _ in selected)]
    if has(*TRANSFER):
        blobs.append(TRANSFER[1])
    available = set(local(['cat-file', '--batch-check=%(objectname) %(objecttype)'],
                          ('\n'.join(blobs) + '\n').encode('ascii')).splitlines())

    def present(blob):
        return f'{blob} blob'.encode('ascii') in available

    if not all(map(present, ANCHORS.values())):
        return
    for source, transform in selected:
        if not present(source.blob):
            continue
        data = local(['cat-file', 'blob', source.blob])
        digest = sha1(b'blob %d\0' % len(data))
        digest.update(data)
        if not data or digest.hexdigest() != source.blob:
            continue
        found = declaration(source.path, data)
        if found is not None and found[0] == source.line and _word(found[1]) == source.word:
            yield source, transform, present(TRANSFER[1])


def _first_premise(target, donor, transform):
    if transform.dual:
        target_true = (target & -target).bit_length() - 1
        donor_true = (donor & -donor).bit_length() - 1
        return (
            'First changed premise: transport `HasCircuitSize` from target to donor without raising `s`, '
            f'and transport the `Monotone2` conclusion back. Use true rows {target_true} (target) and '
            f'{donor_true} (donor) to rule out a defaulted output in either direction. '
            'Check the per-gate default handling and preservation of `Monotone2` and `C.size ≤ s`.'
        )
    if transform.target_to_donor != IDENTITY:
        return (
            'First changed premise: relabel only the six primary inputs, leave gate/invalid indices '
            'unchanged, and show evaluator equality for arbitrary premise circuits. Verify the reverse '
            'relabel preserves `Monotone2` and the same `C.size ≤ s`.'
        )
    return 'First premise: verify the source argument uses the same `HasCircuitSize` and `C.size ≤ s`; no relabel is needed.'


def brief_advice(checkout, pin, statement, *, declaration):
    """Render bounded source advice only; misses and unavailable objects are silent."""
    if not SHA.fullmatch(pin):
        return []
    target = _word(statement)
    if target is None:
        return []
    weight = target.bit_count()
    wanted = {source.word for source in _DONORS if source.word.bit_count() in (weight, ROWS - weight)}
    if not wanted:
        return []
    orbit = _orbit(target, wanted)
    candidates = [(source, orbit[source.word]) for source in _DONORS
                  if source.word in orbit and _replay(target, source.word, orbit[source.word])]
    if not candidates:
        return []
    sections = []
    for source, transform, transfer in _checked_sources(checkout, pin, candidates, declaration):
        if not sections:
            sections = [
                '## Exact accepted Table 2 donor: inspect before synthesis',
                'Advisory only. The positive six-input `HasCircuitSize` → `Monotone2` type and same budget '
                'match. The table replay is not a Lean transport proof; use only permitted imports and '
                'credit any copied helpers.',
                _WIRE_PREMISE,
            ]
        sections.extend([
            f'Accepted source `{pin}:{source.path}` (declaration line {source.line}; blob `{source.blob}`). '
            + source.route,
            f'64 rows checked in both directions: target `0x{target:016x}`, donor `0x{source.word:016x}`; '
            f'`target_to_donor={list(transform.target_to_donor)}`, '
            f'`donor_to_target={list(transform.donor_to_target)}`, `dual={str(transform.dual).lower()}`. '
            'Map each source bit position to its listed destination. For target row `r`, take the donor bit '
            'at the mapped row; with `dual=true`, flip `r` before mapping and complement the donor bit.',
            _first_premise(target, source.word, transform),
        ])
        if transfer and (transform.dual or transform.donor_to_target != IDENTITY):
            sections.append(
                f'Accepted transport pattern at this pin: `{TRANSFER[0]}` (blob `{TRANSFER[1]}`), '
                '`relabel_equiv` (line 6095) and `dual_size` (line 6271). Adapt, do not assume the '
                'reverse `Monotone2` leg is already proved.'
            )
    return sections
