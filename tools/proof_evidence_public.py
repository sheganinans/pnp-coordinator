"""Reduce Proof Ops-reviewed public evidence without fetching or publishing it."""

from hashlib import sha256
import re
from urllib.parse import quote, urlsplit


REPO = 'open-goat/pequalnp-proofs'
UPSTREAM = f'https://github.com/{REPO}'
_SHA = r'[0-9a-f]{40}'
_NUMBER = r'[1-9][0-9]{0,19}'
_GITHUB = r'(?ai:https://github\.com)'
_UPSTREAM = rf'{_GITHUB}/(?ai:{re.escape(REPO)})'
_PR_EVENT = rf'/pull/({_NUMBER})/?#((?:issuecomment|pullrequestreview)-{_NUMBER})'
_DISCUSSION_EVENT = rf'/discussions/({_NUMBER})/?(?:#(discussioncomment-{_NUMBER}))?'
_DISCUSSION = re.compile(
    rf'{_GITHUB}/(?=[A-Za-z0-9-]{{1,39}}/)([A-Za-z0-9](?:-?[A-Za-z0-9])*)'
    rf'/([A-Za-z0-9_.-]{{1,100}}){_DISCUSSION_EVENT}'
)
_COMPARISON_FILE = rf'/blob/({_SHA})/([A-Za-z0-9_./-]+)#(L{_NUMBER}(?:-L{_NUMBER})?)'


def _object(value, fields, label):
    if not isinstance(value, dict) or value.keys() != set(fields.split()):
        raise ValueError(f'{label} has unexpected or missing fields')


def _match(value, pattern, label):
    match = re.fullmatch(pattern, value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f'invalid {label}')
    return match


def _public_path(path):
    if (not isinstance(path, str) or not 0 < len(path) <= 1024 or not path.isprintable()
            or re.match(r'[A-Za-z]:', path) or '\\' in path
            or any(part in ('', '.', '..') or part != part.strip() for part in path.split('/'))):
        raise ValueError('invalid public file path')
    return quote(path)


def _discussion(value):
    owner, repo, number, fragment = _match(value, _DISCUSSION, 'Discussion source URL').groups()
    if repo in ('.', '..'):
        raise ValueError('invalid Discussion source repository')
    url = f'https://github.com/{owner.lower()}/{repo.lower()}/discussions/{number}'
    return f'{url}#{fragment}' if fragment else url


def _acceptance(value, pr):
    _object(value, 'kind url', 'acceptance')
    if value['kind'] == 'upstream_acceptance':
        number, fragment = _match(value['url'], _UPSTREAM + _PR_EVENT, 'acceptance URL').groups()
        if int(number) != pr:
            raise ValueError('acceptance URL does not identify the reviewed PR')
        return f'{UPSTREAM}/pull/{number}#{fragment}'
    if value['kind'] == 'canonical_landing':
        commit, = _match(value['url'], rf'{_UPSTREAM}/commit/({_SHA})/?', 'landing URL').groups()
        return f'{UPSTREAM}/commit/{commit}'
    raise ValueError('acceptance must attest upstream acceptance or canonical landing')


def _comparison(value):
    _object(value, 'classification source_anchor', 'comparison')
    classification = value['classification']
    if classification not in ('different_argument', 'different_construction'):
        raise ValueError('comparison must attest a different argument or construction')
    anchor = value['source_anchor']
    if not isinstance(anchor, str) or len(anchor) > 512:
        raise ValueError('invalid comparison source anchor')
    match = re.fullmatch(_UPSTREAM + _DISCUSSION_EVENT, anchor)
    if match:
        return classification, _discussion(anchor)
    match = re.fullmatch(_UPSTREAM + _PR_EVENT, anchor)
    if match:
        number, fragment = match.groups()
        return classification, f'{UPSTREAM}/pull/{number}#{fragment}'
    match = re.fullmatch(_UPSTREAM + _COMPARISON_FILE, anchor)
    if match:
        commit, path, lines = match.groups()
        return classification, f'{UPSTREAM}/blob/{commit}/{_public_path(path)}#{lines}'
    raise ValueError('invalid comparison source anchor')


def _reviewed_proof(value):
    _object(value, 'pr head blob statement_sha256 gap mode acceptance', 'reviewed proof')
    pr = value['pr']
    if type(pr) is not int or not 0 < pr < 10**20:
        raise ValueError('invalid PR number')
    _match(value['head'], _SHA, 'proof head')
    _match(value['blob'], _SHA, 'proof blob')
    _match(value['statement_sha256'], r'[0-9a-f]{64}', 'statement digest')
    _match(value['gap'], r'(?=.{1,160}\Z)L-[a-z0-9]+(?:-[a-z0-9]+)+', 'gap')
    _match(value['mode'], r'(?=.{1,64}\Z)[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*', 'mode')
    return _acceptance(value['acceptance'], pr)


def review_pair(record):
    """Reduce a reviewed pair; authority and comparison are explicit reviewer attestations."""
    _object(record, 'proofs comparison', 'proof pair')
    proofs = record['proofs']
    if not isinstance(proofs, list) or len(proofs) != 2:
        raise ValueError('proof pair must contain two reviewed proofs')
    acceptance = [_reviewed_proof(proof) for proof in proofs]
    first, second = proofs
    if any(first[field] != second[field] for field in ('statement_sha256', 'gap', 'mode')):
        raise ValueError('proof pair must have the same statement, gap and mode')
    if any(first[field] == second[field] for field in ('pr', 'head', 'blob')):
        raise ValueError('proof pair must have distinct PRs, heads and blobs')
    classification, anchor = _comparison(record['comparison'])
    ordered = sorted(zip(proofs, acceptance), key=lambda item: item[0]['pr'])
    identity = '/'.join(f"{proof['pr']}/{proof['head']}/{proof['blob']}" for proof, _ in ordered)
    key = f'pair:{REPO}:{sha256(identity.encode("ascii")).hexdigest()}'
    links = '; '.join(f"{UPSTREAM}/pull/{proof['pr']} (evidence: {url})" for proof, url in ordered)
    return (key, 'lead', f"Independent proof pair for {first['gap']}: {classification.replace('_', ' ')}. "
                         f'Benchmark candidate: {links}. Comparison: {anchor}')


def _format_url(value):
    if (not isinstance(value, str) or not 0 < len(value) <= 2048 or not value.isascii()
            or any(not 32 < ord(char) < 127 or char == '\\' for char in value)
            or re.search(r'%(?![0-9a-fA-F]{2})', value)):
        raise ValueError('invalid published format or generator URL')
    url = urlsplit(value)
    if (url.scheme != 'https' or not re.fullmatch(
            r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', url.netloc, re.I)):
        raise ValueError('published format or generator must have a public HTTPS URL')


def review_method(record):
    """Reduce a reviewed exact publication event as regeneration, not a new proof."""
    _object(record, 'source_url example format_url reproduced_scope classification', 'method')
    source = _discussion(record['source_url'])
    _object(record['example'], 'commit path', 'accepted example')
    example = record['example']
    _match(example['commit'], _SHA, 'accepted example commit')
    path = _public_path(example['path'])
    _format_url(record['format_url'])
    scope = record['reproduced_scope']
    if (not isinstance(scope, str) or not 0 < len(scope) <= 240
            or not scope.isprintable() or scope != scope.strip()):
        raise ValueError('a precise reproduced scope is required')
    if record['classification'] != 'regeneration':
        raise ValueError('method classification must affirm regeneration, not proof')
    pinned = f"{UPSTREAM}/blob/{example['commit']}/{path}"
    # Free-text review details and the separately supplied format URL do not enter the report.
    return f'method:{source}', 'lead', f'Reproducible method (regeneration, not proof): {source}; accepted example: {pinned}'
