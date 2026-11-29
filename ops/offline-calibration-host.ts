import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, mkdtemp, open, readFile, realpath, rm } from 'node:fs/promises';
import { dirname, isAbsolute, join } from 'node:path';
import { cerebrasHighHandler } from './offline-cerebras-route';
import { calibrationFixture } from './offline-native-fixture';
const model = 'cerebras/gpt-oss-120b';
const requiredControls = ['wire', 'multinode_socket', 'scope_stop', 'prelude_valid', 'prelude_wrong_statement',
  'prelude_placeholder', 'prelude_mutation'];
const supportNames = ['offline-calibration-worker.ts', 'offline-calibration-worker.py', 'offline-cerebras-route.ts',
  'native-worker-task.ts', 'offline-native-diagnostics.ts', 'offline-proof-diagnostic.sh',
  'lead_tools.py', 'lifecycle.py', 'desk.py', '_upstream_controls.py',
  'frozen-native-dispatch.ts', 'native-proof-policy.json', 'lean-toolchain', 'lake-manifest.json'];
const caseOrder = ['core-02', 'core-08', 'core-01', 'core-06', 'core-04', 'core-07', 'core-05', 'core-03'];
const sha = (bytes: Uint8Array) => createHash('sha256').update(bytes).digest('hex');
const listEqual = (a: unknown, b: unknown[]) => Array.isArray(a) && JSON.stringify(a) === JSON.stringify(b);

async function pinned(input: { path: string; sha256: string }) {
  if (!isAbsolute(input.path) || !/^[0-9a-f]{64}$/.test(input.sha256)) throw new Error('expected an exact pinned file');
  const bytes = await readFile(input.path);
  if (sha(bytes) !== input.sha256) throw new Error('pinned input failed verification');
  return bytes;
}
async function exclusive(path: string, value: unknown) {
  const file = await open(path, 'wx', 0o600);
  try { await file.writeFile(JSON.stringify(value) + '\n'); await file.sync(); }
  finally { await file.close(); }
  const dir = await open(dirname(path), 'r');
  try { await dir.sync(); } finally { await dir.close(); }
}
function need(ok: unknown, message: string): asserts ok {
  if (!ok) throw new Error(message);
}

async function childResult(dir: string, name: string, max: number) {
  need(await realpath(dir) === dir, 'unsafe result directory');
  const f = await open(join(dir, name), constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const st = await f.stat();
    need(st.isFile() && st.size <= max, 'unsafe result artifact');
    return await f.readFile();
  } finally { await f.close(); }
}

async function prepare(config: any) {
  const auth = JSON.parse(await pinned(config.authority));
  const queue = JSON.parse(await pinned(config.queue));
  const pool = JSON.parse(await pinned(config.pool));
  need(auth.version === 2 && auth.batch === 'high-2' && auth.turn_and_aggregate_limits === 'none' &&
    auth.queue_sha256 === config.queue.sha256 && auth.pool_sha256 === config.pool.sha256 &&
    listEqual(auth.authorized_positions, [1, 8]) && auth.numeric_arm_limit === 8 && auth.max_parallel === 1 &&
    listEqual(auth.remaining_positions_held, [9, 64]) && auth.separate_billable_smoke === false &&
    auth.automatic_resume === false, 'authority is not the eight-arm serial approval');
  need(queue.pool_sha256 === config.pool.sha256 && queue.status === 'plan_not_launch' && queue.arms.length === 64 &&
    queue.execution_policy.remaining.state === 'held_by_operator' && queue.execution_policy.remaining.automatic_resume === false,
    'precommitted queue/hold mismatch');
  need(pool.origin === 'independent' && pool.cases.length === 8 && config.arms?.length === 8, 'expected exact independent pool');
  need(config.previousTerminals?.length === caseOrder.length, 'expected the complete predecessor block');
  for (let i = 0; i < caseOrder.length; i++) {
    const prior = JSON.parse(await pinned(config.previousTerminals[i]));
    need(prior.position === i + 1 && prior.case === caseOrder[i] &&
      ['submitted_unchecked', 'finished_without_candidate', 'no_candidate'].includes(prior.outcome),
      'predecessor block is not settled');
  }
  for (const control of requiredControls) {
    need(config.controls?.[control]?.outcome === 'passed', `missing preflight evidence: ${control}`);
    await pinned(config.controls[control].evidence);
  }
  const arms = [];
  for (let i = 0; i < caseOrder.length; i++) {
    const entry = config.arms[i], arm = queue.arms[i];
    const id = caseOrder[i];
    need(arm.position === i + 1 && arm.case === id && arm.model === model && arm.requested_effort === 'high' &&
      entry.case === id && entry.capsule.sha256 === arm.case_sha256 && pool.cases.find((c: any) => c.id === id)?.case_sha256 === arm.case_sha256,
      'arm selection/order/hash mismatch');
    const capsule = JSON.parse(await pinned(entry.capsule));
    const manifest = JSON.parse(await pinned(entry.preludeManifest));
    need(manifest.case_sha256 === arm.case_sha256 && isAbsolute(entry.prelude) && await realpath(entry.prelude) === entry.prelude,
      'case prelude binding mismatch');
    need(manifest.version === 2 && manifest.proof_module === `PEqualNP.Outside.L_calibration_${id.replaceAll('-', '_')}`,
      'sealed proof module mismatch');
    const root = dirname(entry.preludeManifest.path);
    need(entry.prelude === join(root, 'prelude') && manifest.files && typeof manifest.files === 'object', 'unexpected prelude layout');
    for (const [file, sha256] of Object.entries(manifest.files)) {
      need(typeof sha256 === 'string' && (file === 'statement.txt' || /^prelude\/(?:[A-Za-z0-9_.-]+\/)*[A-Za-z0-9_.-]+$/.test(file)) &&
         !file.split('/').includes('..'), 'untrusted prelude artifact path');
      await pinned({ path: join(root, file), sha256 });
    }
    need(manifest.files['prelude/PEqualNP/Defs.olean'] && manifest.files['statement.txt'], 'unsealed prelude or statement');
    arms.push({ arm, entry, manifest, statement: capsule.case.statement });
  }
  const paths = config.paths;
  for (const name of ['bwrap', 'engine', 'sdk', 'system', 'runtime', 'python', 'git', 'node']) {
    need(typeof paths[name] === 'string' && isAbsolute(paths[name]) && await realpath(paths[name]) === paths[name], 'expected canonical runtime paths');
  }
  need(paths.engine.startsWith('/nix/store/') && paths.bwrap.startsWith('/nix/store/') &&
    paths.python.startsWith('/nix/store/') && paths.git.startsWith('/nix/store/') && paths.node.startsWith('/nix/store/'), 'expected pinned system executables');
  const support = config.supportFiles;
  need(listEqual(Object.keys(support ?? {}).sort(), [...supportNames].sort()), 'unexpected isolated support set');
  const mounts: string[] = [];
  for (const name of supportNames) {
    await pinned(support[name]);
    mounts.push('--ro-bind', support[name].path, `/offline-controls/${name}`);
  }
  return { arms, paths, mounts };
}

async function main() {
  const [mode, file, digest, results, variant, ...rest] = process.argv.slice(2);
  need((mode === 'verify' || mode === 'fixture') && file && digest && rest.length === 0 &&
    (mode === 'verify' ? !results && !variant : results && ['qualified', 'short'].includes(variant)),
    'usage: offline-calibration-host.ts verify CONFIG SHA256 | fixture CONFIG SHA256 NEW_RESULTS qualified|short');
  const config = JSON.parse(await pinned({ path: file, sha256: digest }));
  const { arms, paths, mounts } = await prepare(config);
  if (mode === 'verify') {
    console.log('Verified exact isolated inputs; no hosted launch is enabled by this stage');
    return;
  }
  need(results && isAbsolute(results), 'expected an absolute private result path');
  await mkdir(results, { mode: 0o700 });
  const { arm, entry, manifest, statement } = arms[caseOrder.indexOf('core-08')];
  const work = join(results, entry.case);
  await mkdir(work, { mode: 0o700 });
  const log = await open(join(work, 'worker.log'), 'wx', 0o600);
  const childRoot = join(work, 'run');
  await mkdir(childRoot, { mode: 0o700 });
  await mkdir(join(childRoot, 'home'), { mode: 0o700 });
  const ephemeral = await mkdtemp('/tmp/pnp-oss-fixture.');
  const socket = join(ephemeral, 'socket');
  const fixture = calibrationFixture(statement, manifest.proof_module, variant === 'qualified');
  const server = Bun.serve({ unix: socket, fetch: cerebrasHighHandler('fixture-not-a-credential', undefined, fixture.send) });
  let code: number | null = null;
  try {
    const child = Bun.spawn([paths.bwrap, '--unshare-all', '--new-session', '--die-with-parent', '--clearenv',
      '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--ro-bind', '/nix/store', '/nix/store',
      '--ro-bind', paths.system, '/system', '--ro-bind', paths.runtime, '/pnp-runtime',
      '--bind', childRoot, '/run', '--ro-bind', entry.capsule.path, '/run/capsule.json',
      '--ro-bind', entry.prelude, '/run/prelude', '--ro-bind', entry.preludeManifest.path, '/run/prelude-manifest.json',
      '--ro-bind', paths.sdk, '/offline-sdk', '--dir', '/offline-controls', ...mounts,
      '--ro-bind', config.supportFiles['offline-proof-diagnostic.sh'].path, '/run/proof.sh',
      '--ro-bind', socket, '/inference.sock', '--symlink', '/system/bin/bash', '/bin/sh',
      '--symlink', '/system/bin/env', '/usr/bin/env', '--chdir', '/run',
      '--setenv', 'HOME', '/run/home', '--setenv', 'BUN_BE_BUN', '1', '--setenv', 'GIT_ALLOW_PROTOCOL', '',
      '--setenv', 'GIT_CONFIG_GLOBAL', '/dev/null', '--setenv', 'PYTHONDONTWRITEBYTECODE', '1',
      '--setenv', 'PATH', `${dirname(paths.python)}:${dirname(paths.git)}:${dirname(paths.node)}:/pnp-runtime/elan/toolchains/leanprover--lean4---v4.36.0/bin:/system/bin`,
      '--', paths.engine, '/offline-controls/offline-calibration-worker.ts', '/run/capsule.json', entry.capsule.sha256,
      entry.preludeManifest.sha256], { stdin: 'ignore', stdout: log.fd, stderr: log.fd });
    code = await child.exited;
  } finally {
    await server.stop(true);
    await log.close();
    await rm(ephemeral, { recursive: true, force: true });
    await exclusive(join(work, 'transport.json'), { ...fixture.counts(), worker_exit_code: code });
  }
  const counts = fixture.counts();
  need(code === 0 && counts.calls === 10 && counts.bytes > 256 * 1024,
    'native fixture did not cross the historical request limits and settle');
  const resultDir = join(childRoot, 'result');
  const outcome = JSON.parse((await childResult(resultDir, 'result.json', 64 * 1024)).toString());
  need(outcome.case === arm.case && outcome.arm_id === arm.id && outcome.position === arm.position &&
    outcome.case_sha256 === arm.case_sha256 && outcome.statement_sha256 === manifest.statement_sha256 &&
    outcome.prefix_sha256 === manifest.prefix_sha256 && outcome.proof_module === manifest.proof_module &&
    outcome.first_input_ms > 0 && outcome.outcome === 'submitted_unchecked', 'exact terminal receipt mismatch');
  const candidate = await childResult(resultDir, 'candidate.lean', 512 * 1024);
  const blob = createHash('sha1').update(`blob ${candidate.length}\0`).update(candidate).digest('hex');
  need(sha(candidate) === outcome.source_sha256 && outcome.source_sha256 === fixture.sha256 && blob === outcome.git_blob &&
    outcome.frozen_at_ms >= outcome.first_input_ms, 'frozen bytes, blob or timing mismatch');
  const diagnostics = JSON.parse((await childResult(join(childRoot, '.native-diagnostics'), 'receipt.json', 64 * 1024)).toString());
  need(diagnostics.stop_reason === outcome.outcome && diagnostics.first_input_ms === outcome.first_input_ms &&
    diagnostics.frozen_at_ms === outcome.frozen_at_ms && diagnostics.child_transcript?.state === 'present' &&
    diagnostics.child_transcript.metrics?.completed_provider_turns === 10, 'missing exact native transcript evidence');
  await exclusive(join(work, 'terminal.json'), { position: arm.position, case: arm.case, outcome: outcome.outcome, ...counts });
  console.log(`Native fixture ${variant}: ${outcome.outcome}; ${counts.calls} requests; native diagnostics retained`);
}

try { await main(); }
catch (error) { console.error(`calibration host stopped: ${(error as Error).message}`); process.exitCode = 1; }
