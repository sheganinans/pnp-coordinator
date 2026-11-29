"""Prepare and freeze a one-lease synthetic journal; never call the desk or a checker."""
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

import desk  # pyright: ignore[reportMissingImports] # Verified fixture mount.
import lifecycle  # pyright: ignore[reportMissingImports] # Verified fixture mount.

ROOT = Path('/run')
WORK = ROOT / '.workdir'
CAPSULE = ROOT / 'capsule.json'
CONTROLS = Path('/offline-controls')
PRELUDE = ROOT / 'prelude'
MANIFEST = ROOT / 'prelude-manifest.json'
POOL_SHA = 'ec4c382f0625499548ff5e5c656b30878e2d1f1b1c7445847baacdc5143c8bfa'
PIN = '1fea2131e636288102e94ffd82c62d8e1e3651e1'
# Exact frozen serial arm order and exact bytes, not identities inferred from capsule metadata.
ARMS = (
    ('core-02', '5a09ffd737a232fa180da22f53e4480c24555abc66ed7ef825c0626121a4f1a8'),
    ('core-08', 'c4e45c769125a6d800973f33c714d4dd43f55fe82df4737cdfa81d64a633a983'),
    ('core-01', 'f312ffb7670dafafd0a9e875e695d17a1d419acc0bb4490b3be9f7237854f6a0'),
    ('core-06', '301324002160eaaf274cd15dc5fea62d20b15c97125ddcb3618cc8b68f18fadd'),
    ('core-04', '4d725ddf8a8d1b89c57a87b6ebe0bc54f854e15405c1f62663070725af66f289'),
    ('core-07', '14073c0d2449922d3d13a0094d32fbb6c0ed55ea0e943b908043c721390d6ddd'),
    ('core-05', 'b84dcb34394e7ead2ba1441fea34e3f6829969acaa4742b28f9e251ffbde2a5a'),
    ('core-03', '202b74c9f8c740e71408f39fa1f722b4e597514c50e5f45c5a69f5edd842cb32'),
)
FIXTURE_CODE = {
    '_upstream_controls.py': '2cde39485797e6b615d141c298535462e3725ac2be2f6ebd1ccb8d2e907a0ec5',
    'desk.py': '559872044f96aefed4fd21cefa971729e10c2d1991e209c0fccddeac61732397',
    'lead_tools.py': 'f91daf5d573020988245fe710e7b6843f25c2ad09fd856f3511e1142082440d0',
    'lifecycle.py': '4b27cdc80c559a4893fd74cd2090293d124647c80a698a331054f89dbaa66e2b',
    'native-parity-dispatch.ts': '0953e1f5c27da210eb95dbcdc6143cb031b9a278330bfe7fa4966d8dae3adf74',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def read(path):
    require(path.resolve(strict=True) == path and path.is_file(), f'invalid regular input: {path.name}')
    return path.read_bytes()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True) + '\n').encode()


def fsync_dir(path):
    with lifecycle._directory(path) as fd:
        os.fsync(fd)


def exclusive_durable(path, data):
    with path.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def prepare(capsule_sha, manifest_sha, lean):
    capsule = read(CAPSULE)
    seal = read(MANIFEST)
    require(digest(capsule) == capsule_sha and digest(seal) == manifest_sha, 'frozen input receipt mismatch')
    frozen = json.loads(capsule)
    manifest = json.loads(seal)
    case, pins = frozen['case'], frozen['pins']
    case_id = case['id']
    require((case_id, capsule_sha) in ARMS, 'unapproved case or capsule bytes')
    position = ARMS.index((case_id, capsule_sha)) + 1
    statement_sha = digest(case['statement'].encode())
    prefix_sha = digest(case['lean_prefix'].encode())
    expected = {key: pins[key] for key in ('accepted_pin', 'verifier_pin', 'lean_toolchain',
                 'mathlib_manifest_sha256', 'worker_policy_sha256', 'native_worker_launcher_sha256', 'imports')}
    expected.update(version=1, origin='offline-calibration-derived', case=case_id, case_sha256=capsule_sha,
                    pool_sha256=POOL_SHA, statement_sha256=statement_sha, prefix_sha256=prefix_sha,
                    root_module='PEqualNP.Defs', child_module='PEqualNP.Defs.CalibrationPrelude', lean_path='prelude')
    require(all(manifest[key] == value for key, value in expected.items()), 'prelude binding mismatch')
    require(pins['accepted_pin'] == pins['verifier_pin'] == PIN and pins['imports'] == ['Init'], 'wrong checker substrate')
    files = manifest['files']
    require(files['statement.txt'] == statement_sha and
            {'prelude/PEqualNP/Defs.olean', 'prelude/PEqualNP/Defs/CalibrationPrelude.olean'} <= files.keys(),
            'incomplete prelude receipt')
    prelude_files = {name: value for name, value in files.items() if name != 'statement.txt'}
    names = set()
    require(PRELUDE.is_dir() and PRELUDE.resolve(strict=True) == PRELUDE and os.statvfs(PRELUDE).f_flag & os.ST_RDONLY,
            'prelude must be a read-only directory mount')
    for directory, dirs, filenames in os.walk(PRELUDE):
        for name in dirs:
            require(not (Path(directory) / name).is_symlink(), 'unexpected symlink in prelude')
        for name in filenames:
            path = Path(directory) / name
            rel = path.relative_to(ROOT).as_posix()
            require(rel in prelude_files and digest(read(path)) == prelude_files[rel], 'prelude file bytes mismatch')
            names.add(rel)
    require(names == prelude_files.keys(), 'incomplete prelude directory')
    require(all(os.statvfs(path).f_flag & os.ST_RDONLY for path in (CAPSULE, MANIFEST, *CONTROLS.iterdir())),
            'capsule, seal and controls must be read-only mounts')
    require(digest(Path(lean).resolve(strict=True).read_bytes()) == manifest['lean_sha256'], 'sealed Lean executable mismatch')
    require(read(CONTROLS / 'lean-toolchain').decode().strip() == pins['lean_toolchain'], 'Lean toolchain mismatch')
    controls = {**FIXTURE_CODE, 'lake-manifest.json': pins['mathlib_manifest_sha256'],
                'native-proof-policy.json': pins['worker_policy_sha256'],
                'frozen-native-dispatch.ts': pins['native_worker_launcher_sha256']}
    require(all(digest(read(CONTROLS / name)) == value for name, value in controls.items()), 'fixture control bytes mismatch')

    # Same prepare/ack sequence as the verified parity fixture. This authority file
    # only admits a fabricated local grant; no credential or running desk is present.
    WORK.mkdir(mode=0o700)
    gap = f'L-calibration-{case_id}'
    run = WORK / 'runs' / f'{gap}-synthetic'
    (run / 'scratch').mkdir(mode=0o700, parents=True)
    (run / 'tree').mkdir()
    (run / 'work.md').write_text('Independent offline calibration.\n')
    theorem = gap.replace('-', '_')
    target = f'{theorem}.lean'
    (run / 'brief.md').write_text(f'''# Independent calibration: {case_id}

{case['task']}

Mode: check. Accepted and verifier pin: {PIN}.
Use one `.lean` source in `scratch`, beginning with `import PEqualNP.Defs`.
Declare `theorem {theorem} :` with the exact statement below. Do not restate the prelude
or use placeholders, new axioms, private context, or historical examples.

```lean
{case['statement']}
```

The read-only `/run/prelude` module supplies these exact definitions (for reference only):

```lean
{case['lean_prefix']}
```

For local diagnostics only, run `lean` on your scratch source; `LEAN_PATH` already starts
with the sealed prelude and the Lean binary is pinned. No Git checkout or publication is in
scope. Submit via the mounted scoped tool with your `.lean` basename and the SHA-256 of the
exact candidate bytes. Queueing freezes the arm; it is not a checker result.
''', encoding='utf-8')
    now = time.time()
    lease = str(uuid4())
    raw = json_bytes(dict(gap=dict(id=gap, file='lean/PEqualNP/Outside/' + target,
                                  module='PEqualNP.Outside.' + theorem, imports=['PEqualNP.Defs'],
                                  statement=case['statement'], kind='check', level='warmup'),
                          lease=dict(id=lease, expires_at=datetime.fromtimestamp(now + 3600, timezone.utc).isoformat())))
    auth = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff='networkless synthetic calibration only')
    (WORK / 'authority.json').write_bytes(json_bytes(auth))
    with desk.writer(WORK) as db, db:
        require(desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, raw), now, auth, now)[0] == 'grant ' + gap,
                'could not seed exact synthetic grant')
    lifecycle.issue(WORK, gap, lease, run, PIN, now=now)
    with desk._local_writer(WORK) as db:
        desk._ack_dispatch(db, gap, now, run=str(run))
    binding = dict(gap=gap, run=str(run), ref=PIN)
    substrate = dict(expected, lean_version=manifest['lean_version'], lean_sha256=manifest['lean_sha256'],
                     prelude_manifest_sha256=manifest_sha, prelude_files=prelude_files,
                     native_parity_dispatch_sha256=FIXTURE_CODE['native-parity-dispatch.ts'])
    info = {**substrate, 'binding': binding, 'position': position,
            'arm_id': f'{case_id}:cerebras/gpt-oss-120b:high', 'mode': 'check', 'path': 'lean/PEqualNP/Outside/' + target,
            'candidate_imports': ['PEqualNP.Defs']}
    (WORK / 'binding.json').write_bytes(json_bytes(info))
    return binding


def freeze(attempted, request_bytes, no_candidate_reason):
    data = json.loads(read(WORK / 'binding.json'))
    binding = data.pop('binding')
    with sqlite3.connect((WORK / 'desk' / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute('SELECT * FROM lead_job').fetchall()
        require(len(rows) == 1 and rows[0]['run'] == binding['run'] and rows[0]['base'] == PIN,
                'wrong synthetic journal binding')
        row = rows[0]
        phase = row['phase']
        if phase == 'working' and not no_candidate_reason:
            return None
        require(phase in ('working', 'release', 'queued') and all(row[key] is None for key in ('ready', 'commit_sha', 'pr')),
                'unexpected checker or publication state')
        require(not db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_timing'").fetchone(),
                'unexpected checker or publication timing')
        if phase == 'release':
            release = db.execute('SELECT reason,queued FROM release_queue WHERE lease=?', (row['lease'],)).fetchone()
            require(release is not None and release['reason'] == row['reason'], 'missing durable finish decision')
    clock = json.loads(read(WORK / 'first-input.json'))
    start = clock['first_input_ms']
    terminal_at = row['submitted_at'] if phase == 'queued' else release['queued'] if phase == 'release' else time.time()
    end = round(terminal_at * 1000)
    require(isinstance(start, int) and start > 0 and end >= start, 'invalid task timing')
    require(1 <= attempted <= 6 and 0 < request_bytes <= 262144, 'invalid observed inference counts')
    data.update(outcome={'queued': 'submitted_unchecked', 'release': 'finished_without_candidate', 'working': 'no_candidate'}[phase],
                route='cerebras/gpt-oss-120b', model='cerebras/gpt-oss-120b', effective_effort='high', requested_effort='high',
                first_input_ms=start, frozen_at_ms=end, elapsed_ms=end - start, checker_runs=0, pr_writes=0,
                attempted_calls=attempted, serialized_request_bytes=request_bytes,
                cap={'attempted_calls': 6, 'request_bytes_per_call': 65536, 'request_bytes_total': 262144,
                     'requested_output_tokens_per_call': 4096, 'requested_output_tokens_total': 24576, 'wall_ms': 300000})
    out = ROOT / '.terminal'
    out.mkdir(mode=0o700)
    if phase == 'queued':
        source = row['source']
        require(row['revision'] == 1 and isinstance(source, bytes) and digest(source) == row['source_sha'],
                'wrong queued source snapshot')
        data.update(revision=1, source_sha256=row['source_sha'],
                    git_blob=sha1(f'blob {len(source)}\0'.encode() + source).hexdigest())
        exclusive_durable(out / 'candidate.lean', source)
    else:
        require(row['revision'] == 0 and row['source'] is None and row['source_sha'] is None,
                'unsubmitted arm has candidate state')
        if phase == 'release':
            require(row['reason'] in lifecycle.UNRESOLVED, 'invalid finish reason')
            data['finish_reason'] = row['reason']
        else:
            require(no_candidate_reason in ('native_task_returned', 'inference_cap_exhausted'), 'invalid no-candidate outcome')
            data['no_candidate_reason'] = no_candidate_reason
    exclusive_durable(out / 'result.json', json_bytes(data))
    fsync_dir(out)
    out.rename(ROOT / 'result')
    fsync_dir(ROOT)
    return data['outcome']


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1] == 'prepare' and len(sys.argv) == 5:
        print(json.dumps(prepare(*sys.argv[2:])))
    elif sys.argv[1] == 'freeze' and len(sys.argv) == 5:
        print(json.dumps(freeze(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])))
    else:
        raise SystemExit('invalid calibration helper arguments')
