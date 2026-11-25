"""Freeze the parked predecessors into private local evidence; activate separately."""
import argparse
import csv
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from uuid import UUID

ROOT = Path(__file__).resolve().parent
NAMES = ('pequalnp', 'pequalnp2', 'pequalnp3', 'pequalnp4', 'pequalnp5')
WORK = ROOT / '.workdir'
ARCHIVE = 'retirement'
STATE = Path('.workdir/coordinator')
EXCLUDED = {'.workdir/elan', '.workdir/nix-runtime', '.workdir/sat-deps',
            '.workdir/mathlib-cache', '.workdir/pnp-home/lake-cache'}
UUID_PATTERN = re.compile(rb'(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
LIMITS = [
    'Frozen local bytes only. Not a live desk query, backup of remote services, or grant to delete.',
    'Operator attests every predecessor is quiescent, cannot reacquire, and excluded caches, '
    'packages, toolchains and build outputs contain no unique work.',
    'Already-deleted/unrecorded data cannot be reconstructed. Shallow repositories retain '
    'their recorded history boundary; held commits are independently bundled with ancestry.',
    'Original modes, mtimes and internal link targets are metadata; scripts, hooks and Git config '
    'are historical data, not installed programs. Do not run historical scripts.',
    'SHA-256 detects damage, not a malicious same-user rewrite. Keep a separate backup.',
]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def plain(path):
    require(path.absolute() == path.resolve(), f'expected a path without links: {path}')
    return path


def private_dir(path):
    info = plain(path).stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, f'need an owner-only directory: {path}')


def dump(obj):
    return (json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()


def frozen(root):
    def text(rel):
        return plain(root / rel).read_text()
    ledger = json.loads(text(STATE / 'intake.json'))
    require(ledger['version'] == 2, 'unrecognized predecessor ledger')
    work = json.loads(text('.pnp/work.json'))
    require(isinstance(work['current_leases'], list) and isinstance(work['live_jobs'], list),
            'unexpected predecessor work ledger')
    require(isinstance(ledger['leases'], dict) and isinstance(ledger['recoveries'], list)
            and all(type(row['active']) is bool for row in ledger['leases'].values()), 'unknown lease state')
    floor = ledger['not_before']
    require(type(floor) in (int, float) and math.isfinite(floor) and floor >= 0, 'invalid retry floor')
    retired = {str(UUID(uid)) for uid in ledger['leases']}
    retired.update(str(UUID(r['retired_uuid'])) for r in ledger['recoveries'] if r.get('retired_uuid'))
    reader = csv.DictReader(io.StringIO(text(STATE / 'queue.tsv')), delimiter='\t', strict=True)
    require(reader.fieldnames == ['parent', 'cut', 'commit', 'previous_pr', 'state'], 'unexpected queue format')
    rows = list(reader)
    for row in rows:
        require(None not in row and all(row.values()) and re.fullmatch(r'R_[a-z0-9]+_\d+_\d+', row['cut'])
                and re.fullmatch(r'[0-9a-f]{40}', row['commit']), 'invalid held queue row')
    report = dict(owner=text(STATE / 'owner').strip(), pending=ledger['pending'] is not None,
                  registered=sum(row['active'] for row in ledger['leases'].values()),
                  work_leases=len(work['current_leases']), live_jobs=len(work['live_jobs']),
                  held_queue_rows=len(rows), not_before=floor)
    return report, retired, rows


def parked(report):
    require(report['owner'] == 'parked' and not any(report[k] for k in
            ('pending', 'registered', 'work_leases', 'live_jobs')),
            'old operator must park, reconcile pending requests and drain leases/jobs first')


def excluded(rel):
    return (str(rel) in EXCLUDED or rel.name == '__pycache__'
            or (rel.parent.name == '.lake' and rel.name in ('build', 'config', 'packages')))


def inventory(root):
    """Inventory every entry without traversing links, even ignored/untracked files."""
    entries, skipped = {}, {}

    def walk(folder):
        for p in folder.iterdir():
            rel = p.relative_to(root)
            s = p.lstat()
            if excluded(rel):
                skipped[str(rel)] = os.readlink(p) if p.is_symlink() else 'omitted'
                continue
            require(rel == Path('.git') or rel.name != '.git', f'unsupported nested checkout: {p}')
            if rel.parts[0] == '.git':
                require(not p.is_symlink() and rel.as_posix() not in {
                    '.git/commondir', '.git/gitdir', '.git/worktrees', '.git/modules', '.git/info/grafts',
                    '.git/objects/info/alternates', '.git/objects/info/http-alternates'}
                    and p.suffix != '.promisor', f'non-standalone Git storage: {p}')
            require(stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode),
                    f'cannot preserve special file: {p}')
            entries[rel] = (s.st_mode, s.st_mtime_ns, s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns)
            if stat.S_ISDIR(s.st_mode):
                walk(p)
    require(plain(root / '.git').is_dir(), f'missing standalone Git directory: {root}')
    walk(root)
    return entries, skipped


def stored(name, rel):
    base = Path('checkouts') / name
    if rel.parts[0] != '.git':
        return base / 'files' / rel
    # Keep the object store readable without trusting historical Git configuration or hooks.
    inert = len(rel.parts) > 1 and rel.parts[1] in ('config', 'config.worktree', 'hooks')
    return (base / ('git-inert' if inert else 'git-data')).joinpath(*rel.parts[1:])


def stream(src, dst=None, ids=None):
    h = hashlib.sha256()
    tail = b''
    with src.open('rb') as inp:
        while chunk := inp.read(1 << 20):
            h.update(chunk)
            if dst is not None:
                dst.write(chunk)
            if ids is not None:
                data = tail + chunk
                ids.update(match.decode().lower() for match in UUID_PATTERN.findall(data))
                tail = data[-35:]
    return h.hexdigest()


def collect(root, stage, ids):
    entries, skipped = inventory(root)
    files, metadata, links = {}, {}, {}
    for rel, (mode, mtime, *_) in entries.items():
        src, key = root / rel, stored(root.name, rel)
        dst = stage / key
        metadata[str(rel)] = (mode, mtime)
        if stat.S_ISLNK(mode):
            target = src.resolve(strict=True)
            require(target.is_relative_to(root) and (target == root or target.relative_to(root) in entries),
                    f'unarchived link target: {src}')
            links[str(rel)] = {'original': os.readlink(src), 'archived_target': str(target.relative_to(root))}
        elif stat.S_ISDIR(mode):
            dst.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with dst.open('xb') as out:
                files[str(key)] = stream(src, out, ids if rel.parts[0] in ('.pnp', '.workdir') else None)
    return (entries, skipped), files, dict(mode_mtime_ns=metadata, links=links, excluded=skipped)


def git(gitdir, *args, alternates=(), stdin=None):
    env = dict(PATH=os.environ['PATH'], HOME='/dev/null', LC_ALL='C', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL='/dev/null', GIT_ALLOW_PROTOCOL='file', GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    if alternates:
        require(all(os.pathsep not in str(p) for p in alternates), 'ambiguous Git object path')
        env['GIT_ALTERNATE_OBJECT_DIRECTORIES'] = os.pathsep.join(map(str, alternates))
    return subprocess.run(['git', '--git-dir', str(gitdir), '-c', 'core.hooksPath=/dev/null',
                           '-c', 'core.fsmonitor=false', '-c', 'gc.auto=0', *args],
                          check=True, env=env, input=stdin, stdout=subprocess.PIPE).stdout


def pins(rows):
    return {f"refs/held/{r['cut']}/{r['commit']}": r['commit'] for r in rows}


def proof_store(work):
    """A pinned import must not resolve its objects or write refs outside this coordinator."""
    repo = plain(work / 'proofs/.git')
    require(repo.is_dir(), 'prepare the independent local proof checkout first')
    for rel in ('commondir', 'objects/info/alternates', 'objects/info/http-alternates'):
        require(not os.path.lexists(repo / rel), f'external proof Git storage: {rel}')
    # The prepared checkout can have local linked worktrees; these operations need
    # only its main object/ref stores, never their per-worktree administrative paths.
    for name in ('objects', 'refs', 'logs', 'packed-refs', 'HEAD', 'config'):
        p = repo / name
        if os.path.lexists(p):
            plain(p)
            for q in (p, *p.rglob('*')):
                info = q.lstat()
                require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                        f'non-independent proof Git entry: {q}')
    return repo


def bundle(stage, rows, work):
    if not rows:
        return
    objects = [stage / stored(n, Path('.git/objects')) for n in NAMES]
    if (work / 'proofs').exists():
        objects.append(proof_store(work) / 'objects')
    with tempfile.TemporaryDirectory(dir=stage) as tmp:
        repo = Path(tmp) / 'pins.git'
        git(repo, 'init', '-q', '--bare', '--template=')
        for ref, sha in pins(rows).items():
            git(repo, 'update-ref', ref, sha, alternates=objects)
        out = stage / 'held.bundle'
        git(repo, 'bundle', 'create', str(out), '--all', alternates=objects)
        # A fresh repository with no alternates or network must resolve every pinned byte.
        clean = Path(tmp) / 'verify.git'
        git(clean, 'init', '-q', '--bare', '--template=')
        import_pins(clean, out, rows)
        git(clean, 'fsck', '--full', '--no-dangling')


def import_pins(repo, path, rows):
    # Read a file, not a remote URL; no fetch refspec, config rewrite, or network.
    advertised = dict(line.split(' ', 1)[::-1]
                      for line in git(repo, 'bundle', 'unbundle', str(path)).decode().splitlines())
    wanted = pins(rows)
    require(advertised == wanted, 'bundle refs differ from frozen held queue')
    for row in rows:
        sha, cut = row['commit'], row['cut']
        require(git(repo, 'cat-file', '-t', sha) == b'commit\n'
                and git(repo, 'cat-file', '-t', f'{sha}:lean/PEqualNP/Outside/{cut}.lean') == b'blob\n',
                f'invalid pinned proof: {cut}')
    existing = set(git(repo, 'for-each-ref', '--format=%(refname)', 'refs/held').decode().splitlines())
    commands = ''.join(f'{"verify" if ref in existing else "create"} {ref} {sha}\n'
                       for ref, sha in wanted.items())
    git(repo, 'update-ref', '--stdin', stdin=commands.encode())


def verify(archive):
    """Read-only, including when predecessor paths no longer exist."""
    private_dir(archive)
    for name in ('manifest.json', 'manifest.sha256'):
        require(plain(archive / name).is_file(), f'missing archive {name}')
    raw = (archive / 'manifest.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == (archive / 'manifest.sha256').read_text().strip(),
            'archive manifest checksum mismatch')
    manifest = json.loads(raw)
    require(manifest['version'] == 1 and set(manifest['sources']) == set(NAMES), 'incomplete archive')
    expected = manifest['files']
    dirs, regular = set(), set()
    for name, source in manifest['sources'].items():
        for rel, (mode, _) in source['mode_mtime_ns'].items():
            if stat.S_ISLNK(mode):
                require(rel in source['links'], f'missing link record: {name}/{rel}')
                continue
            path = stored(name, Path(rel))
            dirs.update(str(p) for p in path.parents if p != Path('.'))
            (dirs if stat.S_ISDIR(mode) else regular).add(str(path))
    require(regular == set(expected) - {'held.bundle'}, 'file inventory disagrees with source metadata')
    found, seen_dirs = set(), set()
    def walk(folder):
        for p in folder.iterdir():
            rel = str(p.relative_to(archive))
            info = p.lstat()
            require(info.st_uid == os.getuid() and not info.st_mode & 0o077,
                    f'non-private archive entry: {rel}')
            if stat.S_ISDIR(info.st_mode):
                seen_dirs.add(rel)
                walk(p)
            else:
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f'non-standalone entry: {rel}')
                if rel not in ('manifest.json', 'manifest.sha256'):
                    require(rel in expected and stream(p) == expected[rel], f'archive inventory mismatch: {rel}')
                    found.add(rel)
    walk(archive)
    require(found == set(expected) and seen_dirs == dirs, 'missing or unexpected archive entries')
    report, ids, rows = frozen(archive / 'checkouts' / NAMES[-1] / 'files')
    parked(report)
    require(ids <= set(manifest['retired']) and bool(rows) == ('held.bundle' in expected),
            'archive inconsistent with frozen coordinator')
    return manifest, report, rows


def syncdir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(source_root, work, note, *, quiescent):
    """Programmatic fixture interface; callers need not set a special umask."""
    require(work.resolve() != WORK or source_root.resolve() == ROOT.parent,
            'fixture sources cannot publish to the real coordinator')
    mask = os.umask(0o077)
    try:
        return _snapshot(source_root, work, note, quiescent)
    finally:
        os.umask(mask)


def _snapshot(source_root, work, note, quiescent):
    require(quiescent, 'confirm all five owners, workers, waiters and writers are stopped and remain so')
    private_dir(work)
    require(not os.path.lexists(work / 'authority.json'), 'already active')
    archive = work / ARCHIVE
    require(not os.path.lexists(archive), 'snapshot already exists; use inspect')
    roots = [plain(source_root / n) for n in NAMES]
    missing = [r.name for r in roots if not r.is_dir()]
    require(not missing, f'cannot certify missing source(s): {", ".join(missing)}; restore first')
    require(not any(work.is_relative_to(r) for r in roots), 'archive cannot be inside a predecessor')
    handoff = note.read_text().strip()
    require(handoff, 'need a written handoff from the old operator')
    with plain(roots[-1] / STATE / 'intake.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        parked(frozen(roots[-1])[0])
        with tempfile.TemporaryDirectory(prefix='.retirement-', dir=work) as tmp:
            stage = Path(tmp) / ARCHIVE
            stage.mkdir(mode=0o700)
            before, sources, files, ids = {}, {}, {}, set()
            for root in roots:
                before[root], hashes, sources[root.name] = collect(root, stage, ids)
                files.update(hashes)
                db = stage / stored(root.name, Path('.git'))
                git(db, 'fsck', '--full', '--no-dangling')
                sources[root.name]['refs'] = git(db, 'for-each-ref', '--format=%(objectname) %(refname)').decode().splitlines()
                sources[root.name]['shallow'] = (db / 'shallow').exists()
            report, known, rows = frozen(stage / 'checkouts' / NAMES[-1] / 'files')
            parked(report)
            bundle(stage, rows, work)
            if rows:
                files['held.bundle'] = stream(stage / 'held.bundle')
            manifest = dump(dict(version=1, files=files, sources=sources, handoff=handoff,
                                 retired=sorted(ids | known), limitations=LIMITS))
            (stage / 'manifest.json').write_bytes(manifest)
            (stage / 'manifest.sha256').write_text(hashlib.sha256(manifest).hexdigest() + '\n')
            verify(stage)
            require(all(inventory(root) == before[root] for root in roots),
                    'source inventory changed during snapshot; keep all originals')
            for folder, _, names in os.walk(stage, topdown=False):
                for name in names:
                    with (Path(folder) / name).open('rb') as f:
                        os.fsync(f.fileno())
                syncdir(folder)
            require(not os.path.lexists(archive), 'snapshot already exists')
            stage.rename(archive)
            syncdir(work)
    return archive


def activate(work, *, confirmed):
    require(confirmed, 'explicit activation confirmation required')
    private_dir(work)
    authority = work / 'authority.json'
    require(not os.path.lexists(authority), 'successor already enabled')
    archive = work / ARCHIVE
    manifest, report, rows = verify(archive)
    if rows:
        import_pins(proof_store(work), archive / 'held.bundle', rows)
    data = dump(dict(handle='sheganinans', not_before=report['not_before'], retired=manifest['retired'],
                     handoff=manifest['handoff']))
    with tempfile.NamedTemporaryFile(dir=work) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        os.link(f.name, authority)
    syncdir(work)


def inspect(source_root, work):
    archive = work / ARCHIVE
    out = dict(successor_enabled=os.path.lexists(work / 'authority.json'), archive='absent')
    if os.path.lexists(archive):
        manifest, report, _ = verify(archive)
        return out | dict(archive='verified', sources=list(NAMES), archived_files=len(manifest['files']),
                          frozen=report, limitations=manifest['limitations'])
    missing = [n for n in NAMES if not (source_root / n).is_dir()]
    out['missing_sources'] = missing
    if NAMES[-1] not in missing:
        out['predecessor'] = frozen(source_root / NAMES[-1])[0]
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('inspect', help='read the redacted predecessor or verify the local archive')
    snap = sub.add_parser('snapshot', help='freeze and verify all five checkouts; does not enable authority')
    snap.add_argument('--handoff', type=Path, required=True, help='written handoff from the outgoing operator')
    snap.add_argument('--confirm-quiescent', action='store_true', required=True,
                      help='attest all writers/waiters are drained and parked permanently; exclusions are rebuildable')
    act = sub.add_parser('activate', help='verify local snapshot, pin held cuts and enable local authority')
    act.add_argument('--confirm-activate', action='store_true', required=True)
    args = parser.parse_args()
    if args.action == 'inspect':
        print(json.dumps(inspect(ROOT.parent, WORK), indent=2))
    elif args.action == 'snapshot':
        print('Verified frozen archive (authority still disabled):',
              snapshot(ROOT.parent, WORK, args.handoff, quiescent=args.confirm_quiescent))
    else:
        activate(WORK, confirmed=args.confirm_activate)
        print('Local authority enabled from verified archive. No desk or GitHub request was made.')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, csv.Error, subprocess.CalledProcessError) as e:
        raise SystemExit(f'handoff: {e}')
