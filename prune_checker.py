"""Compact materialized accepted sources in confirmed terminal checker trees."""
from hashlib import sha256
import json
from pathlib import Path
import re

from lifecycle_publish import PublishError, _stage, _verified


PROOF_PATH = re.compile(r'lean/PEqualNP/Outside/[LV]_[A-Za-z0-9_-]+\.lean')
SHA = re.compile(r'[a-f0-9]{40}')


def sweep(work, db, cutoff, *, apply, limit, git, in_use):
    rows = db.execute('''
        SELECT j.run, j.revision, j.ready, j.commit_sha, j.source_sha
        FROM lead_job j JOIN lease l ON l.id=j.lease
        WHERE j.phase='submitted' AND l.closed='submitted' AND j.pr IS NOT NULL
          AND j.ready IS NOT NULL AND j.commit_sha IS NOT NULL AND j.source_sha IS NOT NULL
          AND EXISTS (SELECT 1 FROM request r WHERE r.lease=l.id AND r.action='release'
                      AND r.outcome IN ('released','gone') AND r.received<=?)
          AND NOT EXISTS (SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL)
    ''', (cutoff,)).fetchall()
    count = 0
    for row in rows:
        run = Path(row['run'])
        if run.parent != work / 'runs' or type(row['revision']) is not int or row['revision'] < 1:
            continue
        try:
            if not _compact(work, run.name, row, apply, git, in_use):
                continue
        except (OSError, PublishError, ValueError):
            continue  # Missing, moved or inconsistent evidence is not eligible.
        print(f'prune checker {"compacted" if apply else "eligible"} {run.name} {row["revision"]}', flush=True)
        count += 1
        if count >= limit:
            break
    return count


def _compact(work, run, row, apply, git, in_use):
    stage = _stage(work, work / 'verify/lifecycle' / run / str(row['revision']))
    ready = json.loads(row['ready'])
    path = ready.get('path') if isinstance(ready, dict) else None
    if not isinstance(path, str) or not PROOF_PATH.fullmatch(path):
        return False
    tree, _ = _verified(stage, ready)
    metadata = tree / '.git'
    if (not metadata.is_dir() or metadata.resolve() != metadata
            or (metadata / 'info/sparse-checkout').exists()):
        return False
    proof = tree / path
    if (proof.resolve() != proof or not proof.is_file() or proof.stat().st_size > 512 * 1024
            or sha256(proof.read_bytes()).hexdigest() != row['source_sha'] or in_use(tree)):
        return False
    head = git(tree, 'rev-parse', '--verify', 'HEAD^{commit}')
    base = ready.get('base')
    if (not isinstance(base, str) or not SHA.fullmatch(base) or not SHA.fullmatch(row['commit_sha'])
            or head.returncode or head.stdout.strip() != base.encode('ascii')):
        return False
    if not apply:
        return True
    # Keep the checked file and full Git index. Other accepted Outside files
    # remain reconstructible from the immutable commit and accepted objects.
    pat = f'/*\n!/lean/PEqualNP/Outside/*\n/{path}\n'.encode()
    compacted = git(tree, 'sparse-checkout', 'set', '--no-cone', '--stdin', data=pat)
    if compacted.returncode:
        raise OSError('terminal checker sparse-checkout failed')
    return True
