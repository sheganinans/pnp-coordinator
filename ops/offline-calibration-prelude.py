#!/usr/bin/env python3
"""Derive and verify one offline calibration prelude from the exact approved pool.

Mount only BUNDLE/prelude, read-only, as the first LEAN_PATH entry for both the
Worker and the deferred checker. Keep manifest.json and statement.txt outside
Worker control. Pass the build-emitted manifest SHA-256 independently to verify;
a hash computed from the bundle at check time is not an approval anchor.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

POOL_SHA256 = 'ec4c382f0625499548ff5e5c656b30878e2d1f1b1c7445847baacdc5143c8bfa'
PIN = '1fea2131e636288102e94ffd82c62d8e1e3651e1'
CHECKLEMMA_SOURCE_SHA256 = '86997b026ef2b80d738df77f4c214166cf5b0b2ea8cc98d4bd3c8b5e420dbdd5'
TOOLCHAIN = 'leanprover/lean4:v4.36.0'
LEAN_VERSION = ('Lean (version 4.36.0, x86_64-unknown-linux-gnu, '
                'commit 611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9, Release)')
MATHLIB_SHA256 = 'd0af863cde532caaef1b1bee0d63ec47100208e33e488309cb80abc88b8f1509'
CASES = tuple(f'core-{n:02}' for n in range(1, 9))
ROOT_MODULE = 'PEqualNP.Defs'
CHILD_MODULE = ROOT_MODULE + '.CalibrationPrelude'
ROOT = 'prelude/PEqualNP/Defs'
CHILD = ROOT + '/CalibrationPrelude'
STATEMENT = 'statement.txt'
MANIFEST = 'manifest.json'
DIRECTORIES = {'prelude', 'prelude/PEqualNP', ROOT}
ARTIFACTS = {ROOT + '.olean', CHILD + '.olean'}

# Match CheckLemma's dynamic import and statement elaboration environment, not
# a frontend `import Mathlib`, which loads additional elaboration artifacts.
STATEMENT_PROBE = r'''import Lean
open Lean

unsafe def main (args : List String) : IO UInt32 := do
  let [file] := args | throw <| IO.userError "expected the statement file"
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let env ← importModules #[{ module := `Mathlib }, { module := `PEqualNP.Defs }] {}
    (trustLevel := 0) (loadExts := true)
  let defs := env.header.moduleNames.filter (fun n => n.getRoot == `PEqualNP)
  unless defs == #[`PEqualNP.Defs.CalibrationPrelude, `PEqualNP.Defs] do
    throw <| IO.userError s!"unexpected statement definitions: {defs}"
  let stmt ← IO.FS.readFile file
  match Parser.runParserCategory env `term stmt "<recorded statement>" with
  | .error e => throw <| IO.userError e
  | .ok _ => pure ()
  let src := "set_option autoImplicit false\ndef CalibrationStatementBinding : Prop :=\n(\n" ++ stmt ++ "\n)\n"
  let (bound, msgs) ← Elab.process src env {} (fileName := "<recorded statement>")
  for msg in msgs.toList do
    if msg.severity matches .error then IO.eprintln (← msg.toString)
  return if msgs.hasErrors || (bound.find? `CalibrationStatementBinding).isNone then 1 else 0
'''.encode('utf-8')


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def file_sha256(path):
    with path.open('rb') as infile:
        return hashlib.file_digest(infile, 'sha256').hexdigest()


def load_case(pool, case_id):
    raw_pool = pool.read_bytes()
    need(sha256(raw_pool) == POOL_SHA256, 'pool is not the exact approved calibration pool')
    entry = next(item for item in json.loads(raw_pool)['cases'] if item['id'] == case_id)
    raw_capsule = pool.with_name(case_id + '.json').read_bytes()
    need(sha256(raw_capsule) == entry['case_sha256'], 'capsule SHA-256 does not match the approved pool')
    capsule = json.loads(raw_capsule)
    case, pins = capsule['case'], capsule['pins']
    need(capsule['version'] == 1 and case['id'] == case_id and case['stratum'] == 'check/core',
         'unexpected capsule schema, case identity or stratum')
    need(pins['accepted_pin'] == pins['verifier_pin'] == PIN and pins['lean_toolchain'] == TOOLCHAIN
         and pins['mathlib_manifest_sha256'] == MATHLIB_SHA256 and pins['imports'] == ['Init'],
         'capsule pins or original imports do not match approval')
    prefix, statement = (case[key].encode('utf-8') for key in ('lean_prefix', 'statement'))
    manifest = {
        'version': 2,
        'origin': 'offline-calibration-derived',
        'case': case_id,
        'case_sha256': entry['case_sha256'],
        'pool_sha256': POOL_SHA256,
        'statement_sha256': sha256(statement),
        'prefix_sha256': sha256(prefix),
        'mode': 'check',
        'proof_module': 'PEqualNP.Outside.L_calibration_' + case_id.replace('-', '_'),
        'root_module': ROOT_MODULE,
        'child_module': CHILD_MODULE,
        'lean_path': 'prelude',
        'checklemma_source_sha256': CHECKLEMMA_SOURCE_SHA256,
    }
    manifest.update({key: pins[key] for key in (
        'accepted_pin', 'verifier_pin', 'lean_toolchain', 'mathlib_manifest_sha256',
        'worker_policy_sha256', 'native_worker_launcher_sha256', 'imports',
    )})
    source = {
        ROOT + '.lean': f'import {CHILD_MODULE}\n'.encode('ascii'),
        CHILD + '.lean': b'import Init\n\n' + prefix,
        STATEMENT: statement,
    }
    return manifest, source


def load_runtime(runtime, manifest):
    need((runtime / 'lean-toolchain').read_bytes() == (TOOLCHAIN + '\n').encode('ascii'),
         'runtime lean-toolchain file differs from approval')
    raw_mathlib = (runtime / 'lake-manifest.json').read_bytes()
    need(sha256(raw_mathlib) == MATHLIB_SHA256, 'runtime Mathlib manifest differs from approval')
    toolchain = (runtime / 'elan/toolchains' / TOOLCHAIN.replace('/', '--').replace(':', '---')).resolve(strict=True)
    manifest.update(lean_sha256=file_sha256(toolchain / 'bin/lean'), lean_version=LEAN_VERSION)
    names = [item['name'] for item in json.loads(raw_mathlib)['packages']]
    need(all(re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', name) for name in names), 'invalid Lake package name')
    return toolchain, names


def run_lean(bwrap, runtime, toolchain, bundle, args, packages=(), *, writable=False):
    # No inherited environment, network, coordinator checkout, candidate, credentials or desk.
    base = [str(bwrap), '--unshare-all', '--die-with-parent', '--new-session', '--clearenv',
            '--ro-bind', '/nix/store', '/nix/store', '--dev', '/dev', '--proc', '/proc',
            '--tmpfs', '/tmp', '--setenv', 'HOME', '/tmp', '--setenv', 'TMPDIR', '/tmp',
            '--ro-bind', str(toolchain), '/toolchain',
            '--setenv', 'LEAN_SYSROOT', '/toolchain', '--setenv', 'PATH', '/toolchain/bin',
            '--bind' if writable else '--ro-bind', str(bundle), '/bundle']
    lean_path = ['/bundle/prelude']
    if packages:
        base += ['--ro-bind', str((runtime / 'packages').resolve(strict=True)), '/packages']
        lean_path += [f'/packages/{name}/.lake/build/lib/lean' for name in packages]
    command = base + ['--chdir', '/bundle/prelude', '--setenv', 'LEAN_PATH', ':'.join(lean_path),
                      '--', '/toolchain/bin/lean', *args]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90, check=False)
    if result.returncode:
        raise ValueError(f'Lean sandbox failed (exit {result.returncode}):\n'
                         + result.stdout.decode('utf-8', errors='replace').rstrip())
    return result.stdout


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def bundle_hashes(bundle, source, *, sealed):
    files = set(source) | ARTIFACTS
    expected = DIRECTORIES | files | ({MANIFEST} if sealed else set())
    seen = set()
    for directory, dirs, entries in os.walk(bundle):
        for name in dirs + entries:
            path = Path(directory) / name
            key = path.relative_to(bundle).as_posix()
            need(key in expected and not path.is_symlink(), f'unexpected bundle entry: {key}')
            need(path.is_dir() if key in DIRECTORIES else path.is_file(), f'invalid bundle entry: {key}')
            if sealed:
                need(path.stat().st_mode & 0o222 == 0, f'writeable bundle entry: {key}')
            seen.add(key)
    need(seen == expected, f'missing bundle entries: {sorted(expected - seen)}')
    for key, content in source.items():
        need((bundle / key).read_bytes() == content, f'exact frozen source mismatch: {key}')
    return {key: file_sha256(bundle / key) for key in sorted(files)}


def encode_manifest(manifest):
    return (json.dumps(manifest, sort_keys=True, indent=2) + '\n').encode('ascii')


def build(args, manifest, source, toolchain, packages):
    output = args.output
    need(not os.path.lexists(output), 'build output already exists')
    bwrap = args.bwrap.resolve(strict=True)
    os.umask(0o077)
    os.nice(8)  # Low CPU priority, without idle I/O throttling of cold imports.
    with tempfile.TemporaryDirectory(prefix='.offline-calibration-prelude-', dir=output.parent) as scratch:
        bundle = Path(scratch)
        (bundle / ROOT).mkdir(parents=True)
        for key, content in source.items():
            (bundle / key).write_bytes(content)
        version = run_lean(bwrap, args.runtime, toolchain, bundle, ['--version']).decode('ascii').strip()
        need(version == LEAN_VERSION, 'Lean version does not match the pinned runtime')
        for target in (CHILD, ROOT):
            run_lean(bwrap, args.runtime, toolchain, bundle,
                     ['-j1', '-M4096', '--root=/bundle/prelude', '-o', f'/bundle/{target}.olean',
                      f'/bundle/{target}.lean'], writable=True)

        # This elaborates a Prop-valued term, not a proof; the probe is never mounted.
        probe = bundle / 'StatementBinding.lean'
        probe.write_bytes(STATEMENT_PROBE)
        run_lean(bwrap, args.runtime, toolchain, bundle,
                 ['-j1', '--root=/bundle', '--run', '/bundle/StatementBinding.lean',
                  '/bundle/statement.txt'], packages)
        probe.unlink()

        manifest['files'] = bundle_hashes(bundle, source, sealed=False)
        raw_manifest = encode_manifest(manifest)
        (bundle / MANIFEST).write_bytes(raw_manifest)
        for key in (*manifest['files'], MANIFEST):
            path = bundle / key
            with path.open('rb') as infile:
                os.fchmod(infile.fileno(), 0o400)
                os.fsync(infile.fileno())
        for key in (ROOT, 'prelude/PEqualNP', 'prelude', '.'):
            path = bundle / key
            path.chmod(0o500)
            fsync_dir(path)
        need(not os.path.lexists(output), 'build output already exists')
        bundle.rename(output)
        fsync_dir(output.parent)
    return sha256(raw_manifest)


def verify(args, manifest, source):
    bundle = args.output
    need(bundle.is_dir() and not bundle.is_symlink() and bundle.stat().st_mode & 0o222 == 0,
         'expected a sealed bundle directory')
    need(not (bundle / MANIFEST).is_symlink() and (bundle / MANIFEST).is_file(), 'invalid manifest file')
    raw_manifest = (bundle / MANIFEST).read_bytes()
    need(sha256(raw_manifest) == args.manifest_sha256, 'manifest SHA-256 differs from the trusted build digest')
    manifest['files'] = bundle_hashes(bundle, source, sealed=True)
    need(raw_manifest == encode_manifest(manifest), 'manifest metadata or file hashes differ from the bound inputs')
    return args.manifest_sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    for command in ('build', 'verify'):
        sub = subparsers.add_parser(command)
        sub.add_argument('--pool', type=Path, required=True, help='exact frozen pool.json beside the capsules')
        sub.add_argument('--case', choices=CASES, required=True)
        sub.add_argument('--runtime', type=Path, required=True, help='private pinned Lean and Mathlib runtime')
        sub.add_argument('--output', type=Path, required=True, help='one case bundle directory')
        if command == 'build':
            sub.add_argument('--bwrap', type=Path, required=True, help='trusted bubblewrap executable')
        else:
            sub.add_argument('--manifest-sha256', required=True, help='independently recorded build digest')
    args = parser.parse_args()
    try:
        manifest, source = load_case(args.pool, args.case)
        toolchain, packages = load_runtime(args.runtime, manifest)
        digest = (build(args, manifest, source, toolchain, packages) if args.command == 'build'
                  else verify(args, manifest, source))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f'offline calibration prelude: {exc}\n')
    print(digest)


if __name__ == '__main__':
    main()
