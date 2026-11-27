import { execFile } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { lstatSync, realpathSync } from 'node:fs';
import { lstat, readdir, realpath } from 'node:fs/promises';
import { basename, dirname, isAbsolute, join, normalize } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import type { AgentSession } from '@oh-my-pi/pi-coding-agent';
import type { AgentRegistryApi } from '@oh-my-pi/pi-coding-agent/registry/agent-registry';
import type { isLocalAgentSession } from '@oh-my-pi/pi-coding-agent/session/agent-session-handle';
import { attachNativeExploration, opportunityJournal, type NativeExplorationFault, type NativeExplorationSettled, type NativeTaskReceipt } from './native_explore';

export interface NativeDispatchOptions {
  readonly root: string;
  readonly python: string;
  readonly runtime: string;
  readonly sessionFile: string;
  readonly opportunityExploration?: boolean;
  readonly report?: (event: NativeDispatchReport) => void;
}

type Operation = 'status' | 'binding' | 'mode' | 'load-lead' | 'load-frontier' |
  'policy' | 'reserve' | 'mount' | 'begin' | 'cancel' | 'invoke' | 'record';

export type NativeDispatchReport =
  | ({ state: 'fault'; operation: Operation; gap?: string; run?: string } & Partial<Receipt>)
  | ({ state: 'fault'; gap?: never } & NativeExplorationFault)
  | ({ state: 'opportunity-settled'; gap?: never } & NativeExplorationSettled)
  | ({ state: 'dispatched' | 'stale'; gap: string; run: string } & Receipt)
  | { state: 'policy'; revision: string }
  | { state: 'detached'; reason: 'stopped' | 'owner-changed' };

export interface NativeDispatchAttachment {
  stop(): Promise<void>;
  dispose(): Promise<void>;
}

interface NativeMode {
  readonly main: string;
  readonly enabled: (session: AgentSession) => boolean;
  readonly taskLimit: (session: AgentSession) => number;
  readonly jobLimit: (session: AgentSession) => number;
  readonly irc?: { registry: AgentRegistryApi; isLocal: typeof isLocalAgentSession };
}
interface Binding { gap: string; run: string; ref: string }
interface Reservation extends Binding { attempt: string }
interface Receipt { job: string; agent: string }
type Pending = Reservation & Receipt;
interface Held extends Binding { expiry: number; attempt?: string; invoking: boolean }
interface Status { armed: boolean; held: unknown[] }
interface BridgeTool {
  execute(id: string, params: Record<string, unknown>, signal: AbortSignal): Promise<unknown>;
}
interface Retained {
  sessionFile: string;
  sessionId: string;
  active: boolean;
  lead?: boolean;
  frontier?: boolean;
  pending: Map<string, Pending>;
  proofJobs: Set<NativeTaskReceipt['job']>;
  uncertain: Set<string>;
}

const retainedBySession = new WeakMap<AgentSession, Retained>();
const SHA = /^[0-9a-f]{40}$/;
const UUID = /[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/i;
const PERSISTED_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const ATTEMPT = /^[0-9a-f]{32}$/;
const GAP = /^L-[a-z0-9]+(?:-[a-z0-9]+)+$/;
const RUN_NAME = /^[A-Za-z0-9_.-]+$/;
const NATIVE_ID = /^[A-Za-z0-9_.-]{1,160}$/;
const CONTROL = /[\u0000-\u001f\u007f]/;
const POLL_MS = 1000;
const CLI_MS = 5000;
const EVAL_SECONDS = 8;
const ADMISSION_MS = 12000;
const PROOF_CAPACITY = 5; // Keep room for the ordinary desk capacity, even before grants arrive.

interface ProofPolicy {
  readonly order: 'ledger' | 'expiry';
  readonly retainedNotes: number;
  readonly guidance: string;
  readonly revision: string;
}

function object(value: unknown): Record<string, unknown> | undefined {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function matches(value: unknown, pattern: RegExp): value is string {
  return typeof value === 'string' && !CONTROL.test(value) && pattern.test(value);
}

function absolute(path: unknown): path is string {
  return typeof path === 'string' && !CONTROL.test(path) && isAbsolute(path) && normalize(path) === path;
}

function regularFile(path: string): boolean {
  try { return lstatSync(path).isFile(); } catch { return false; }
}

function shellWord(value: string): string {
  return `'${value.replaceAll("'", "'\"'\"'")}'`;
}

function readStatus(value: unknown): Status {
  const row = object(value);
  if (!row || (row.authority !== 'authorized' && row.authority !== 'standby') ||
      typeof row.intake_armed !== 'boolean' ||
      (row.upstream_stop !== null && !matches(row.upstream_stop, SHA)) || !Array.isArray(row.held)) {
    throw new Error('invalid local status');
  }
  return { armed: row.authority === 'authorized' && row.intake_armed && row.upstream_stop === null, held: row.held };
}

function readHeld(value: unknown, runs: string, sessionId: string): Held | undefined {
  const row = object(value);
  if (!row || typeof row.state !== 'string') throw new Error('invalid held row');
  if (row.state !== 'ready' && row.state !== 'dispatch-reserved' && row.state !== 'dispatch-invoking') return;
  const { gap, run, ref, expiry } = row;
  if (!matches(gap, GAP) || gap.length > 160 || !absolute(run) || dirname(run) !== runs ||
      !matches(basename(run), RUN_NAME) || UUID.test(basename(run)) || !matches(ref, SHA) ||
      typeof expiry !== 'number' || !Number.isFinite(expiry)) {
    throw new Error('invalid held binding');
  }
  if (row.state === 'ready') {
    if (row.claim !== undefined) throw new Error('ready binding has a claim');
    return { gap, run, ref, expiry, invoking: false };
  }
  const claim = object(row.claim);
  const invoking = row.state === 'dispatch-invoking';
  if (!claim || !matches(claim.attempt, ATTEMPT) || !matches(claim.session, NATIVE_ID) ||
      claim.phase !== (invoking ? 'invoking' : 'reserved')) throw new Error('invalid native claim');
  if (claim.session !== sessionId) return;
  return { gap, run, ref, expiry, attempt: claim.attempt, invoking };
}

async function previousNotes(binding: Binding, limit: number): Promise<string[]> {
  if (limit === 0) return [];
  const runs = dirname(binding.run);
  const prefix = `${binding.gap}-`;
  const suffix = /^(\d{1,12})-[A-Za-z0-9_]+$/;
  const current = basename(binding.run);
  const currentEpoch = suffix.exec(current.slice(prefix.length))?.[1];
  if (!current.startsWith(prefix) || currentEpoch === undefined) return [];
  try {
    // Preparation names runs <exact-gap>-<unix-seconds>-<nonce>. Don't infer
    // statement equivalence from the gap; the lead checks it against the brief.
    const dirs: { name: string; epoch: number }[] = [];
    for (const entry of await readdir(runs, { withFileTypes: true })) {
      if (!entry.isDirectory() || entry.name === current || !entry.name.startsWith(prefix)) continue;
      const stamp = suffix.exec(entry.name.slice(prefix.length))?.[1];
      const epoch = Number(stamp);
      if (stamp !== undefined && epoch <= Number(currentEpoch)) {
        dirs.push({ name: entry.name, epoch });
      }
    }
    dirs.sort((a, b) => b.epoch - a.epoch || b.name.localeCompare(a.name));
    const notes: string[] = [];
    for (const { name } of dirs.slice(0, 4 * limit)) {
      const path = join(runs, name, 'work.md');
      try {
        if ((await lstat(path)).isFile() && await realpath(path) === path) notes.push(path);
      } catch { /* Older context is advisory. */ }
      if (notes.length === limit) break;
    }
    return notes;
  } catch { return []; }
}

function assignment(binding: Binding, root: string, scope: string, frontier: boolean, notes: string[],
    helpers: boolean, guidance: string): string {
  const { gap, run, ref } = binding;
  return [
    `Own the exact prepared assignment for ${gap}. Read ${JSON.stringify(join(run, 'brief.md'))} for the posted statement, mode, assumptions, authorized bounds or shard, and pinned examples. Accepted pin: ${ref}.`,
    `Use ${JSON.stringify(join(run, 'tree'))} as the proof tree and ${JSON.stringify(join(run, 'scratch'))} as private writable scratch. For diagnostic builds use \`PNP_TREE=${shellWord(join(run, 'tree'))} bash ${shellWord(join(root, 'proof.sh'))} build MODULE\`; this is not submission verification. For sparse checkout examples use local Git at the exact pin.`,
    `You are the sole writer of ${JSON.stringify(join(run, 'work.md'))}. Record your actual native job ID, decisions, material checks, and exact evidence; distinguish bounded computations from Lean-checked results.`,
    ...(notes.length ? [
      `Retained work for this exact gap: ${notes.map(path => JSON.stringify(path)).join(', ')}. Compare the exact statement, mode and hypotheses before reusing evidence. Preserve the first failed premise and exact replay bounds; do not repeat an excluded search or retry a near-witness unchanged.`,
    ] : []),
    `Use ${scope} yourself: status takes no additional arguments; for ordinary one-file proofs submit takes a scratch .lean basename and SHA-256 of the exact candidate bytes; finish takes the honest desk reason and short evidence. Coordinate with Main for results outside this tool's supported modes. Repair the same target on repair; stale means stop and preserve evidence. Queued work is not a confirmed result. Do not pass this tool to specialists or access desk credentials or receipts.`,
    ...(helpers ? [
      `Only for a complete or imminently PR-ready ordinary proof: if a private helper could be useful, use ${scope} assist_status to check for existing advisory work. If needed, use assist with evidence giving only the standalone abstract statement and assumptions. Keep working, and never wait for help or delay checking, submission or release. Replay any useful result yourself and submit through the normal scoped tool. Do not give the helper the posted target, checkout, credentials or tool access.`,
    ] : []),
    guidance,
    ...(frontier ? ['Use the optional local frontier_lookup at the accepted pin when applicable; a miss does not establish absence. Pass relevant evidence, not the tool, to specialists.'] : []),
  ].join('\n\n');
}

/** Attach only from the explicitly enabled, mode-ready host of the pinned Main. */
export async function attachNativeDispatch(session: AgentSession, options: NativeDispatchOptions): Promise<NativeDispatchAttachment> {
  if (!absolute(options.root) || !absolute(options.runtime) || !absolute(options.sessionFile) || !options.sessionFile.endsWith('.jsonl') ||
      (!absolute(options.python) && !matches(options.python, /^python(?:\d+(?:\.\d+)*)?$/)) ||
      (options.report !== undefined && typeof options.report !== 'function')) {
    throw new Error('invalid native dispatch attachment options');
  }
  const root = realpathSync(options.root);
  const sessionId = session.sessionManager.getSessionId();
  const load = (name: string) => import(Bun.resolveSync(`@oh-my-pi/pi-coding-agent${name}`, options.runtime));
  const [{ MAIN_AGENT_ID: main }, { cfgEvalToolsEnabled, cfgEvalAutoBackgroundEnabled, cfgPythonKernelMode },
    { cfgTaskBatch, cfgTaskMaxConcurrency }, { cfgAsyncEnabled, cfgAsyncMaxJobs }] = await Promise.all([
    load(''), load('/eval/settings'), load('/task/settings'), load('/tools/settings'),
  ]);
  const irc = options.opportunityExploration ? await Promise.all([
    load('/registry/agent-registry'), load('/session/agent-session-handle'),
  ]).then(([{ AgentRegistry }, { isLocalAgentSession }]) => ({
    registry: AgentRegistry.global(), isLocal: isLocalAgentSession,
  })).catch(() => undefined) : undefined;
  const mode: NativeMode = {
    main,
    enabled: ({ settings }) => cfgAsyncEnabled.get(settings) && cfgTaskBatch.get(settings) &&
      cfgEvalToolsEnabled.get(settings) && !cfgEvalAutoBackgroundEnabled.get(settings) &&
      cfgPythonKernelMode.get(settings) === 'session',
    taskLimit: ({ settings }) => cfgTaskMaxConcurrency.get(settings),
    // Match the prepared SDK's manager cap; do not change the user's settings.
    jobLimit: ({ settings }) => Math.max(1, Math.floor(Math.min(100, cfgAsyncMaxJobs.get(settings)))),
    irc,
  };
  if (!lstatSync(root).isDirectory() || session.isDisposed || session.isSessionTransitioning ||
      session.getAgentId() !== mode.main || session.sessionFile !== options.sessionFile ||
      !regularFile(options.sessionFile) || !matches(sessionId, PERSISTED_ID)) {
    throw new Error('native dispatch requires the exact persisted Main session');
  }
  let retained = retainedBySession.get(session);
  if (retained?.active) throw new Error('native dispatch already attached to this Main');
  if (!retained || retained.sessionFile !== options.sessionFile || retained.sessionId !== sessionId) {
    retained = { sessionId, sessionFile: options.sessionFile, active: false, pending: new Map(),
      proofJobs: new Set(), uncertain: new Set() };
  }
  // Own the attachment before reading policy asynchronously; session-start
  // callbacks must not race into a second host for the same job manager.
  retained.active = true;
  retainedBySession.set(session, retained);
  try {
    return await new DispatchHost(session, root, options.python, mode, retained, options.report)
      .attach(options.opportunityExploration === true);
  } catch (error) {
    retained.active = false;
    throw error;
  }
}

class DispatchHost {
  readonly #stop = new AbortController();
  readonly #admissions = new Set<Promise<void>>();
  readonly #recording = new Map<string, Promise<void>>();
  readonly #reported = new Set<string>();
  readonly #session: AgentSession;
  readonly #root: string;
  readonly #python: string;
  readonly #mode: NativeMode;
  readonly #retained: Retained;
  readonly #report: NativeDispatchOptions['report'];
  #policy: ProofPolicy | undefined;
  #helpers = false;
  #finished = false;

  constructor(session: AgentSession, root: string, python: string, mode: NativeMode, retained: Retained,
      report: NativeDispatchOptions['report']) {
    this.#session = session;
    this.#root = root;
    this.#python = python;
    this.#mode = mode;
    this.#retained = retained;
    this.#report = report;
  }

  async #loadPolicy(): Promise<ProofPolicy> {
    try {
      const row = object(await this.#cli('native_dispatch.py', ['policy'], this.#stop.signal));
      if (row?.version !== 1 || (row.order !== 'ledger' && row.order !== 'expiry') ||
          typeof row.retained_notes !== 'number' || !Number.isInteger(row.retained_notes) ||
          row.retained_notes < 0 || row.retained_notes > 5 || typeof row.guidance !== 'string' ||
          !row.guidance.trim() || row.guidance.length > 16 * 1024 || CONTROL.test(row.guidance) ||
          !matches(row.revision, /^[0-9a-f]{64}$/)) {
        throw new Error('incompatible proof policy proposal');
      }
      const next = { order: row.order, retainedNotes: row.retained_notes, guidance: row.guidance,
        revision: row.revision } satisfies ProofPolicy;
      if (this.#policy?.revision !== next.revision) {
        this.#emit({ state: 'policy', revision: next.revision });
      }
      this.#policy = next;
      this.#reported.delete('policy\0');
    } catch (error) {
      if (!this.#policy) throw error;
      this.#fault('policy');
    }
    return this.#policy;
  }

  async attach(explore: boolean): Promise<NativeDispatchAttachment> {
    await this.#loadPolicy();
    if (!this.#canStart() || !this.#tools()) throw new Error('Main no longer owns retained task mode');
    const unregister = this.#session.registerSessionChangeCallback(() => this.#stop.abort());
    const proof = this.#loop();
    const stopExploration = explore ? this.#attachExploration() : undefined;
    this.#helpers = stopExploration !== undefined;
    if (stopExploration) {
      if (this.#stop.signal.aborted) void stopExploration();
      else this.#stop.signal.addEventListener('abort', () => { void stopExploration(); }, { once: true });
    }
    const finished = proof.finally(async () => {
      unregister();
      this.#finished = true;
      try { await stopExploration?.(); }
      finally {
        this.#retained.active = false;
        this.#emit({ state: 'detached', reason: this.#pinned() ? 'stopped' : 'owner-changed' });
      }
    });
    const stop = async () => {
      this.#stop.abort();
      await finished;
    };
    return { stop, dispose: stop };
  }

  #attachExploration(): (() => Promise<void>) | undefined {
    try {
      const manager = this.#session.asyncJobManager;
      if (!manager) throw new Error('Main has no native job manager');
      return attachNativeExploration({
        sessionId: this.#retained.sessionId,
        manager,
        execute: {
          leadIsCurrent: async (route, signal) => {
            const lead = await this.#heldLead(manager, route, signal);
            if (signal.aborted || !this.#canStart() || this.#session.asyncJobManager !== manager) {
              throw new Error('owning session changed');
            }
            return lead?.job.status === 'running';
          },
          settled: event => {
            this.#emit({ state: 'opportunity-settled', ...event });
            if (event.outcome === 'completed') void this.#notifyHelper(manager, event);
          },
        },
        command: opportunityJournal(this.#root, this.#python),
        canStart: pending => {
          if (!this.#canStart() || !this.#tools() || this.#session.asyncJobManager !== manager || manager.atCapacity) return false;
          let jobs = pending, tasks = pending, proofs = 0;
          for (const job of manager.getRunningJobs()) {
            jobs++;
            if (job.type === 'task') tasks++;
            if (this.#retained.proofJobs.has(job)) proofs++;
          }
          const room = Math.max(PROOF_CAPACITY - proofs, this.#admissions.size);
          const taskLimit = this.#mode.taskLimit(this.#session);
          return jobs + room < this.#mode.jobLimit(this.#session) && (taskLimit <= 0 || tasks + room < taskLimit);
        },
        invoke: (params, signal) => {
          const tools = this.#canStart() && this.#tools();
          if (!tools || this.#session.asyncJobManager !== manager) throw new Error('owning mode changed after exploration claim');
          return this.#taskReceipt(tools.task, params, signal);
        },
        report: event => this.#emit({ state: 'fault', ...event }),
      });
    } catch {
      this.#emit({ state: 'fault', operation: 'explore-attach' });
    }
  }

  async #heldLead(manager: NonNullable<AgentSession['asyncJobManager']>, { run, revision }: NativeExplorationSettled['route'],
      signal: AbortSignal): Promise<NativeTaskReceipt | undefined> {
    if (signal.aborted || !this.#canStart() || this.#session.asyncJobManager !== manager) {
      throw new Error('owning session changed');
    }
    const current = object(await this.#cli('native_dispatch.py',
      ['helper-route', run, String(revision), this.#retained.sessionId], signal));
    if (signal.aborted || !this.#canStart() || this.#session.asyncJobManager !== manager) {
      throw new Error('owning session changed');
    }
    if (current?.state === 'ineligible') return;
    if (current?.state !== 'current' || !matches(current.job, NATIVE_ID) || !matches(current.agent, NATIVE_ID)) {
      throw new Error('invalid opportunity lead receipt');
    }
    const job = manager.getJob(current.job);
    if (!job) return;
    if (job.id !== current.job || job.type !== 'task' || job.ownerId !== this.#mode.main || job.agentId !== current.agent) {
      throw new Error('native job does not match the exact lead receipt');
    }
    if (job.status !== 'running') return;
    if (job.queued) throw new Error('native lead is not yet running');
    return { job, agent: current.agent };
  }

  async #notifyHelper(manager: NonNullable<AgentSession['asyncJobManager']>, { route }: NativeExplorationSettled): Promise<void> {
    const irc = this.#mode.irc;
    if (!irc) return;
    try {
      const lead = await this.#heldLead(manager, route, this.#stop.signal);
      if (!lead || !this.#canStart() || this.#session.asyncJobManager !== manager ||
          lead.job.status !== 'running' || manager.getJob(lead.job.id) !== lead.job) return;
      const from = this.#mode.main;
      const ref = irc.registry.get(lead.agent);
      const recipient = ref?.session;
      // Hold the exact local session, not an address the IRC bus can resolve
      // again, revive or buffer. Only inject between steps of a live turn.
      if (!ref || ref.kind !== 'sub' || ref.parentId !== from || !recipient ||
          !irc.isLocal(recipient) || recipient.isDisposed || !recipient.isStreaming || !irc.registry.isRunning(ref)) return;
      await recipient.deliverIrcMessage({
        id: randomUUID(), from, to: ref.id, ts: Date.now(), progress: true,
        body: `Advisory helper work settled for revision ${route.revision}. If that revision is still useful, use assist_status on your scoped completion tool. Keep working and do not wait or delay submission.`,
      });
    } catch { /* No replay or revival. The exact event and scoped read remain available. */ }
  }

  #pinned(): boolean {
    const { sessionFile, sessionId } = this.#retained;
    return !this.#session.isDisposed && this.#session.getAgentId() === this.#mode.main &&
      this.#session.sessionFile === sessionFile && this.#session.sessionManager.getSessionId() === sessionId &&
      regularFile(sessionFile);
  }

  #canStart(): boolean {
    return !this.#stop.signal.aborted && this.#pinned() && !this.#session.isSessionTransitioning;
  }

  #emit(event: NativeDispatchReport): void {
    try { this.#report?.(event); } catch { /* Reporting never controls dispatch. */ }
  }

  #fault(operation: Operation, binding?: Binding, receipt?: Receipt): void {
    const key = `${operation}\0${binding?.run ?? ''}`;
    if (this.#reported.has(key)) return;
    this.#reported.add(key);
    this.#emit({ state: 'fault', operation, ...(binding ? { gap: binding.gap, run: binding.run } : {}),
      ...(receipt ? { job: receipt.job, agent: receipt.agent } : {}) });
  }

  #cli(script: 'dispatch_sweep.py' | 'native_dispatch.py', args: readonly string[], signal?: AbortSignal): Promise<unknown> {
    const { promise, resolve, reject } = Promise.withResolvers<unknown>();
    execFile(this.#python, ['-B', join(this.#root, script), ...args], {
      cwd: this.#root, timeout: CLI_MS, killSignal: 'SIGKILL', maxBuffer: 256 * 1024, signal,
    }, (error, stdout) => {
      if (error) return reject(new Error('local dispatch command failed'));
      try { resolve(JSON.parse(stdout) as unknown); } catch { reject(new Error('invalid local dispatch response')); }
    });
    return promise;
  }

  #action(action: 'reserve' | 'begin' | 'cancel' | 'record', binding: Binding, fields: string[]): Promise<unknown> {
    // Do not abort a mutating CLI subprocess on detach (it could already have
    // committed); let its bounded call return the authoritative result.
    return this.#cli('native_dispatch.py', [action, binding.run, ...fields]);
  }

  #tools(): { evaluate: BridgeTool; task: BridgeTool } | undefined {
    const s = this.#session;
    if (!s.asyncJobManager || !this.#mode.enabled(s) || s.getPlanModeState()?.enabled === true ||
        !s.hasBuiltInTool('eval') || !s.hasBuiltInTool('task')) return;
    const evaluate = s.getToolForEvalBridge('eval');
    const task = s.getToolForEvalBridge('task');
    if (evaluate && task) return { evaluate, task };
  }

  async #eval(code: string): Promise<unknown[]> {
    const evaluate = this.#canStart() && this.#tools()?.evaluate;
    if (!evaluate) throw new Error('Main no longer owns this retained mode');
    const signal = AbortSignal.any([this.#stop.signal, AbortSignal.timeout(EVAL_SECONDS * 1000)]);
    const expired = Promise.withResolvers<never>();
    const abort = () => expired.reject(new Error('retained eval interrupted'));
    signal.addEventListener('abort', abort, { once: true });
    try {
      const result = object(await Promise.race([expired.promise, evaluate.execute(`pnp-native-eval-${randomUUID()}`, {
        language: 'py', code, timeout: EVAL_SECONDS,
      }, signal)]));
      if (!result || result.isError === true || object(result.details)?.async !== undefined || !Array.isArray(result.content)) {
        throw new Error('retained eval did not complete');
      }
      return result.content;
    } finally {
      signal.removeEventListener('abort', abort);
    }
  }

  async #setup(kind: 'lead' | 'frontier'): Promise<boolean> {
    if (this.#retained[kind] !== undefined) return this.#retained[kind];
    if (!this.#canStart()) return false;
    // A missing tool or ambiguous setup is operator work, not a reason to
    // overwrite functions/registrations in the retained Python namespace.
    this.#retained[kind] = false;
    try {
      await this.#eval(`%load ${shellWord(join(this.#root, `${kind}_tools.py`))}`);
      this.#retained[kind] = true;
    } catch {
      this.#fault(kind === 'lead' ? 'load-lead' : 'load-frontier');
    }
    return this.#retained[kind];
  }

  async #mount(binding: Binding): Promise<string> {
    const suffix = createHash('sha256').update(binding.run).digest('hex').slice(0, 16);
    const name = `lead_complete_${suffix}`;
    const marker = 'PNP_NATIVE_LEAD=';
    const args = JSON.stringify(binding.run) + (this.#helpers ? ', assistance=True' : '');
    const content = await this.#eval(`print(${JSON.stringify(marker)} + mount_lead(${args}))`);
    let mounted = false;
    for (const block of content) {
      const text = object(block);
      if (text?.type !== 'text' || typeof text.text !== 'string') continue;
      for (const line of text.text.split('\n')) {
        if (!line.startsWith(marker)) continue;
        if (mounted || line !== marker + name) throw new Error('invalid scoped tool registration');
        mounted = true;
      }
    }
    if (!mounted) throw new Error('no scoped tool registration');
    return name;
  }

  async #cancel(binding: Reservation): Promise<void> {
    try {
      const result = object(await this.#action('cancel', binding, [binding.attempt, this.#retained.sessionId]));
      if (result?.state !== 'cancelled') throw new Error('invalid cancellation response');
    } catch { this.#fault('cancel', binding); }
  }

  async #dispatch(held: Held, frontier: boolean, policy: ProofPolicy): Promise<void> {
    let operation: Operation = 'reserve';
    let binding: Reservation | undefined;
    let canCancel = true;
    try {
      if (!this.#canStart()) return;
      let attempt = held.attempt;
      if (attempt === undefined) {
        const result = object(await this.#action('reserve', held, [held.ref, this.#retained.sessionId]));
        if (result?.state === 'ineligible') return;
        if (result?.state !== 'reserved' || !matches(result.attempt, ATTEMPT)) throw new Error('invalid reservation');
        attempt = result.attempt;
      }
      binding = { gap: held.gap, run: held.run, ref: held.ref, attempt };
      if (!this.#canStart()) return;
      operation = 'mount';
      const scope = await this.#mount(binding);
      const notes = await previousNotes(binding, policy.retainedNotes);
      const params = {
        context: 'Own this exact prepared P vs NP proof; the prepared brief defines the target.',
        tasks: [{
          name: `Proof${binding.gap.split('-').at(-1)?.slice(0, 8)}x${scope.slice(-12)}`,
          agent: 'task',
          solutionSpace: 'The exact conclusion, bounds and allowed proof modes are fixed by the brief. The lead chooses the method.',
          tools: frontier ? [scope, 'frontier_lookup'] : [scope],
          task: assignment(binding, this.#root, scope, frontier, notes, this.#helpers, policy.guidance),
        }],
      };
      if (!this.#canStart() || !this.#tools()) return;
      operation = 'begin';
      canCancel = false; // After an ambiguous begin, read the durable claim again; do not guess its phase.
      const result = object(await this.#action('begin', binding, [
        attempt, this.#retained.sessionId, '--policy-revision', policy.revision,
      ]));
      if (result?.state === 'ineligible') { canCancel = true; return; }
      if (result?.state !== 'invoking') throw new Error('invalid start response');
      operation = 'invoke';
      // begin is the last awaited gate: it checks the exact generation, arm and STOP.
      // Never cross a changed Main identity, even when the ledger granted admission.
      const tools = this.#canStart() && this.#tools();
      if (!tools) throw new Error('owning mode changed after admission');
      this.#invoke(tools.task, binding, params);
    } catch {
      this.#fault(operation, binding ?? held);
    } finally {
      if (binding && canCancel) await this.#cancel(binding);
    }
  }

  async #taskReceipt(task: BridgeTool, params: Record<string, unknown>, signal: AbortSignal): Promise<NativeTaskReceipt> {
    const manager = this.#session.asyncJobManager;
    const result = object(await task.execute(`pnp-native-task-${randomUUID()}`, params, signal));
    const info = object(object(result?.details)?.async);
    if (!result || result.isError === true || info?.type !== 'task' || !matches(info.jobId, NATIVE_ID)) {
      throw new Error('native invocation did not return a receipt');
    }
    const job = manager?.getJob(info.jobId);
    if (!job || job.id !== info.jobId || job.type !== 'task' || job.ownerId !== this.#mode.main ||
        !matches(job.agentId, NATIVE_ID)) throw new Error('returned job was not registered to Main');
    return { job, agent: job.agentId };
  }

  #invoke(task: BridgeTool, binding: Reservation, params: Record<string, unknown>): void {
    // Once invocation is possible, never call task again for this run. Keep the
    // real result handler even past the admission deadline so a late receipt is
    // recorded instead of guessed. Other ready bindings do not wait on it.
    this.#retained.uncertain.add(binding.run);
    const deadline = new AbortController();
    const cancelWait = new AbortController();
    const invoked = (async () => {
      try {
        const { job, agent } = await this.#taskReceipt(task, params, AbortSignal.any([deadline.signal, this.#stop.signal]));
        this.#retained.proofJobs.add(job);
        const done = () => { this.#retained.proofJobs.delete(job); };
        void job.promise.then(done, done);
        const receipt = { ...binding, job: job.id, agent };
        this.#retained.pending.set(binding.run, receipt);
        this.#retained.uncertain.delete(binding.run);
        if (!this.#finished) void this.#record(receipt);
      } catch {
        this.#fault('invoke', binding);
      }
    })();
    const timed = sleep(ADMISSION_MS, undefined, { signal: cancelWait.signal }).then(() => {
      deadline.abort();
      this.#fault('invoke', binding);
    }, () => {});
    const settled = Promise.race([invoked, timed]).finally(() => {
      cancelWait.abort();
      this.#admissions.delete(settled);
    });
    this.#admissions.add(settled);
  }

  #record(receipt: Pending): Promise<void> {
    const existing = this.#recording.get(receipt.run);
    if (existing) return existing;
    const work = (async () => {
      try {
        const result = object(await this.#action('record', receipt, [receipt.attempt, this.#retained.sessionId, receipt.job, receipt.agent]));
        if ((result?.state !== 'dispatched' && result?.state !== 'stale') ||
            result.job !== receipt.job || result.agent !== receipt.agent) throw new Error('invalid dispatch acknowledgement');
        this.#retained.pending.delete(receipt.run);
        if (result.state === 'stale') this.#session.asyncJobManager?.cancel(receipt.job, { ownerId: this.#mode.main });
        this.#emit({ state: result.state, gap: receipt.gap, run: receipt.run, job: receipt.job, agent: receipt.agent });
      } catch {
        this.#fault('record', receipt, receipt);
      } finally {
        this.#recording.delete(receipt.run);
      }
    })();
    this.#recording.set(receipt.run, work);
    return work;
  }

  async #scan(): Promise<void> {
    const status = readStatus(await this.#cli('dispatch_sweep.py', ['status'], this.#stop.signal));
    if (!status.armed || !this.#canStart()) return;
    const runs = join(await realpath(join(this.#root, '.workdir')), 'runs');
    const bindings: Held[] = [];
    for (const row of status.held) {
      try {
        const held = readHeld(row, runs, this.#retained.sessionId);
        if (!held || this.#retained.pending.has(held.run)) continue;
        if (held.invoking) { this.#fault('invoke', held); continue; }
        if (!this.#retained.uncertain.has(held.run)) bindings.push(held);
      } catch { this.#fault('binding'); }
    }
    if (bindings.length === 0 || !this.#canStart()) return;
    const policy = await this.#loadPolicy();
    if (policy.order === 'expiry') bindings.sort((a, b) => a.expiry - b.expiry);
    if (!this.#tools()) { this.#fault('mode'); return; }
    if (!await this.#setup('lead')) return;
    const frontier = await this.#setup('frontier');
    for (const held of bindings) {
      if (!this.#canStart()) break;
      await this.#dispatch(held, frontier, policy);
    }
  }

  async #loop(): Promise<void> {
    try {
      while (!this.#stop.signal.aborted && this.#pinned()) {
        // Receipt acknowledgment has no launch gate: the Python guard records
        // the exact native receipt as stale if eligibility has since changed.
        for (const receipt of this.#retained.pending.values()) void this.#record(receipt);
        try { await this.#scan(); } catch { if (!this.#stop.signal.aborted) this.#fault('status'); }
        if (!this.#pinned()) break;
        await sleep(POLL_MS, undefined, { signal: this.#stop.signal }).catch(() => {});
      }
    } finally {
      this.#stop.abort();
      await Promise.all(this.#admissions);
      await Promise.all([...this.#retained.pending.values()].map(receipt => this.#record(receipt)));
    }
  }
}
