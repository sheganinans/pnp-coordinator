"""Identify an exact, still-open own publication of the same ordinary obligation."""
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import monotonic

from brief import _receipt_fields
import lifecycle_publish as publish
import repair_inbox as inbox

INDEX_ENV = 'PNP_NATIVE_PUBLICATIONS_INDEX'
MAX_INDEX = 64 * 1024
MAX_PRIORS = 8
READ_SECONDS = 6
SCOPE = ('id', 'file', 'module', 'statement', 'imports', 'kind', 'level', 'shard_spec', 'prove')


@dataclass(frozen=True, slots=True)
class Prior:
    pr: int
    branch: str
    head: str
    path: str
    blob: str
    old_lease: str | None = None

    def evidence(self):
        return {'pr': self.pr, 'head': self.head, 'path': self.path, 'blob': self.blob}


class Unverified(RuntimeError):
    """A matching historical publication exists but its current status is unknown."""


def _scope(gap):
    # Scheduling level and desk commentary do not change the proof obligation.
    # Import order, exact Lean text, mode and any structured proof data do.
    if (gap.get('search_assignment') is not None or gap.get('shard_spec') is not None
            or gap.get('reductions') not in (None, False)):
        return None
    return (gap['id'], gap['file'], gap['module'], gap['statement'], tuple(gap['imports']),
            publish.checker_mode(gap.get('kind', 'check')), gap.get('prove'))


def _omp(work, scope, lease):
    path = work / 'desk' / 'state.sqlite3'
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_job'").fetchone():
            return []
        rows = db.execute('''SELECT j.lease,j.base,j.source,j.source_sha,j.ready,j.commit_sha,j.pr,l.gap,l.receipt
            FROM lease l JOIN lead_job j ON j.lease=l.id
            WHERE l.gap=? AND l.id<>? AND l.closed='submitted'
              AND j.phase='submitted' AND j.reason='submitted' AND j.pr>0
            ORDER BY j.pr DESC LIMIT ?''', (scope[0], lease, MAX_PRIORS + 1)).fetchall()
    if len(rows) > MAX_PRIORS:
        raise Unverified('Too many earlier own publications for this exact gap.')
    priors = []
    for row in rows:
        old, token = _receipt_fields(json.loads(row['receipt']))
        if _scope(old) != scope:
            continue
        if not publish.uuid_ok(token) or token != row['lease'] or not inbox.exact_sha(row['commit_sha']):
            raise Unverified('Earlier own publication has inconsistent local identity.')
        ready = json.loads(row['ready'])
        publish._ready(row, ready)
        priors.append(Prior(row['pr'], publish._branch(row), row['commit_sha'], ready['path'],
                            ready['git_blob'], token))
    return priors


def _native(path, scope):
    if not path.is_absolute():
        raise Unverified('Native own-publication index must be an explicit absolute path.')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise Unverified('Native own-publication index must be owner-controlled and regular.')
        data = stream.read(MAX_INDEX + 1)
    if len(data) > MAX_INDEX:
        raise Unverified('Native own-publication index exceeds its local bound.')
    index = json.loads(data)
    if (index.keys() != {'version', 'source', 'publications'} or type(index['version']) is not int
            or index['version'] != 1 or index['source'] != 'checkpointed native owner publication journal'
            or not isinstance(index['publications'], list)):
        raise Unverified('Unsupported native own-publication projection.')
    priors = []
    for row in index['publications']:
        if row['gap'] != scope[0]:
            continue
        old = row['scope']
        digest = sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if (old.keys() != set(SCOPE) or digest != row['scope_sha256'] or old['id'] != row['gap']
                or not inbox.positive(row['pr']) or not inbox.SHA256.fullmatch(row['source_sha256'])
                or not all(map(inbox.exact_sha, (row['pin'], row['commit_sha'], row['blob_sha'])))):
            raise Unverified('Native own-publication row does not match its pinned projection.')
        if _scope(old) == scope:
            priors.append(Prior(row['pr'], f'{old["id"]}-{row["pin"][:16]}', row['commit_sha'],
                                old['file'], row['blob_sha']))
    return priors


def _same_open(read, prior):
    route = f'pulls/{prior.pr}'

    def head():
        pr = read(route)
        if (pr.get('number') == prior.pr and isinstance(pr.get('user', {}).get('login'), str)
                and pr['user']['login'].lower() != publish.OWNER):
            return False
        pr = inbox._feedback_pr(lambda _: pr, prior.pr)
        if pr['state'] == 'closed':
            return False
        if ((pr['head']['sha'], pr['head']['ref']) != (prior.head, prior.branch)
                or type(pr.get('changed_files')) is not int or pr['changed_files'] != 1
                or (prior.old_lease is not None and pr['body'].partition('\n')[0].rstrip('\r')
                    != f'Lease: {prior.old_lease}')):
            raise Unverified('An earlier own open PR changed identity; reconcile its exact head.')
        return True

    if not head():
        return False
    files = read(f'{route}/files?per_page=2')
    if (not isinstance(files, list) or len(files) != 1
            or (files[0]['filename'], files[0]['status'], files[0]['sha']) != (prior.path, 'added', prior.blob)):
        raise Unverified('An earlier own open PR no longer matches its exact checked blob.')
    return head()


def find_open(work, receipt, *, api=inbox.get):
    """Return checked own prior evidence, None for no match, or Unverified for uncertain evidence."""
    gap, lease = _receipt_fields(json.loads(receipt))
    scope = _scope(gap)
    if scope is None:
        return None
    try:
        priors = _omp(work, scope, lease)
        if index := os.environ.get(INDEX_ENV):
            priors += _native(Path(index), scope)
        if len(priors) > MAX_PRIORS:
            raise Unverified('Too many earlier own publications for this exact scope.')
        deadline = monotonic() + READ_SECONDS

        def read(route):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise Unverified('Earlier own publication readback exceeded its budget.')
            return api(route, deadline=remaining)

        for prior in priors:
            if _same_open(read, prior):
                return prior
    except (OSError, sqlite3.Error, KeyError, AttributeError, TypeError, ValueError,
            publish.PublishError, inbox.ObservationError):
        raise Unverified('Could not verify earlier own publication evidence.') from None
    return None
