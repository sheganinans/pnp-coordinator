"""Build and inspect only the native fixture's disposable desk journal."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from uuid import UUID


root = Path.cwd().resolve()
source = Path(__file__).resolve().parents[1]
if (root != Path(os.environ['HOME']).resolve() or not root.name.startswith('native-oss-sdk-fixture-')
        or root == source or (root / '.git').exists()):
    raise RuntimeError('expected the isolated native fixture home')
work = root / '.workdir'
if work.is_symlink() or not work.is_dir():
    raise RuntimeError('expected the isolated native fixture work directory')

sys.path.insert(0, str(source))
import desk  # pyright: ignore[reportMissingImports]  # Isolated interpreter uses the source path above.
import lifecycle  # pyright: ignore[reportMissingImports]


GAP = 'L-meta-101'
OTHER_GAP = 'L-meta-102'


def lease_id(number):
    return str(UUID(int=number))


def prepare(gap, number, authority, now):
    lease = lease_id(number)
    stem = gap.replace('-', '_')
    run = work / 'runs' / f'{gap}-fixture-{number}'
    (run / 'scratch').mkdir(parents=True)
    receipt = {'gap': {'id': gap, 'file': f'lean/PEqualNP/Outside/{stem}.lean', 'kind': 'check',
                       'module': f'PEqualNP.Outside.{stem}', 'statement': 'True', 'imports': []},
               'lease': {'id': lease, 'expires_at': datetime.fromtimestamp(now + 3600, timezone.utc).isoformat()}}
    with desk.writer(work) as db, db:
        assert db.execute('SELECT armed FROM intake').fetchone()[0] == 1
        result = desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, json.dumps(receipt).encode()),
                                  now, authority, now)
        assert result == (f'grant {gap}', 0)
    # Do not print or return the completion capability. Main's real Eval mounts it.
    lifecycle.issue(work, gap, lease, run, 'a' * 40, now)
    with desk._local_writer(work) as db:
        desk._ack_dispatch(db, gap, now, run=str(run))
    return {'run': str(run), 'lease': lease, 'gap': gap}


def main(command):
    os.umask(0o077)
    now = time.time()
    if command == 'prepare':
        authority = dict(handle=desk.HANDLE, retired=[], handoff='offline native SDK fixture', not_before=0)
        (work / 'authority.json').write_text(json.dumps(authority))
        # Arm the local synthetic journal only; the production arm CLI refreshes upstream.
        with desk.writer(work) as db, db:
            db.execute('UPDATE intake SET armed=1')
        return {'stale': prepare(GAP, 1, authority, now), 'other': prepare(OTHER_GAP, 2, authority, now)}
    if command == 'reoffer':
        authority = desk.authority(work)
        with desk._local_writer(work) as db:
            result = desk.apply_reply(db, {'action': 'beat', 'gap': GAP, 'lease': lease_id(1)},
                                      desk.Reply(410, None, b'{}'), now, authority, now)
            assert result == ('gone', 1)
        return prepare(GAP, 3, authority, now)
    if command == 'state':
        with desk._journal(desk._desk_directory(work)) as db:
            db.execute('BEGIN')
            return {'queue': [list(row) for row in db.execute(
                        'SELECT lease,reason,program FROM release_queue ORDER BY lease')],
                    'leads': [list(row) for row in db.execute('''
                        SELECT l.id,l.closed,j.phase,j.reason,j.evidence FROM lead_job j
                        JOIN lease l ON j.lease=l.id ORDER BY l.id''')]}
    raise ValueError('unknown isolated journal fixture command')


if __name__ == '__main__':
    print(json.dumps(main(sys.argv[1])))
