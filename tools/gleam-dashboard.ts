import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { readFile, stat } from 'node:fs/promises';
import { dirname, isAbsolute, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { ExtensionAPI, ExtensionContext } from '@oh-my-pi/pi-coding-agent';
import { matchesKey, truncateToWidth } from '@oh-my-pi/pi-tui';
import type { DashboardSnapshot } from './gleam-dashboard-types';
import { connectionLabel, displayText, renderDashboard, renderDashboardWidget, type DashboardViewState } from './gleam-dashboard-view';

const MAX_FRAME_BYTES = 1024 * 1024;
const MAX_SOURCE_BYTES = 256 * 1024;
const WIDGET = 'gleam-dashboard';
// Explicit auto-connect opt-in: PNP_GLEAM_DASHBOARD=ssh|local, or
// .omp/gleam-dashboard.json: { "enabled": true, "mode": "ssh", "sshConfig": "/absolute/config" }.
// sshConfig is optional; env wins over the file. Subagent sessions never auto-connect.
type Mode = 'ssh' | 'local';
type Configuration = { mode: Mode; sshConfig: string };
type OwnedTimer = Timer;

const object = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const integer = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const nullableNumber = (value: unknown) => value === null || integer(value);
const nullableBoolean = (value: unknown) => value === null || typeof value === 'boolean';
const label = (value: unknown): value is string => typeof value === 'string' && value.length <= 1024;
const nullableLabel = (value: unknown) => value === null || label(value);
const time = (value: unknown) => value === null || integer(value) && value <= 8_640_000_000_000_000;
const messages = (value: unknown) => Array.isArray(value) && value.length <= 256 && value.every(label);
const attemptView = (value: unknown): boolean => value === null || object(value) && integer(value.id)
  && label(value.lane) && label(value.phase) && time(value.startedAt) && time(value.endedAt)
  && ['firstTokenMs', 'inputTokens', 'outputTokens', 'cachedInputTokens', 'queueMs', 'runMs', 'peakKiB']
    .every(key => nullableNumber(value[key]));
const diagnosticView = (value: unknown): boolean => value === null || object(value)
  && label(value.kind) && label(value.source) && time(value.at);

/** Check every displayed field before accepting an untrusted NDJSON frame. */
export function isDashboardSnapshot(value: unknown): value is DashboardSnapshot {
  if (!object(value) || value.version !== 1 || !integer(value.observedAt) || !time(value.observedAt)) return false;
  const { owner, stop, route, slots, generations, issues } = value;
  if (!object(owner) || typeof owner.available !== 'boolean' || !nullableNumber(owner.pid)
    || !nullableBoolean(owner.armed) || !nullableBoolean(owner.stopped)
    || !['capacity', 'charged', 'pendingTakes', 'pendingOperations'].every(key => nullableNumber(owner[key]))) return false;
  if (!object(stop) || !['present', 'absent', 'unknown'].includes(stop.marker as string)
    || !['fresh', 'stale', 'unknown'].includes(stop.freshness as string) || !time(stop.checkedAt) || !nullableLabel(stop.reason)) return false;
  if (!object(route) || typeof route.available !== 'boolean' || !nullableLabel(route.active) || !messages(issues)) return false;
  if (!Array.isArray(generations) || generations.length > 64 || !generations.every(generation => object(generation)
    && label(generation.name) && typeof generation.available === 'boolean'
    && nullableLabel(generation.bootSha256) && nullableLabel(generation.activeSha256)
    && nullableNumber(generation.abi) && nullableBoolean(generation.paused))) return false;
  if (!Array.isArray(slots) || slots.length > 64) return false;
  let agentCount = 0;
  return slots.every(slot => {
    if (!object(slot) || !label(slot.gap) || !nullableLabel(slot.generation) || !nullableLabel(slot.scopePhase)
      || typeof slot.available !== 'boolean' || !nullableBoolean(slot.working) || !time(slot.lastActivityAt)
      || !time(slot.workerStartedAt) || !time(slot.workerResolvedAt)
      || !messages(slot.issues)) return false;
    const { lease, release, publication, agents, candidates, outcomes } = slot;
    if (!object(lease) || !['issuedAt', 'expiresAt', 'lastAcknowledgedBeatAt'].every(key => time(lease[key]))
      || !['admitted', 'terminal', 'halted', 'closed'].every(key => nullableBoolean(lease[key]))) return false;
    if (!object(release) || !label(release.state) || !nullableNumber(release.replyStatus) || !time(release.at)) return false;
    if (!object(publication) || !label(publication.state) || !nullableNumber(publication.pr) || !nullableNumber(publication.checkedCandidates)) return false;
    if (!Array.isArray(agents) || (agentCount += agents.length) > 4096) return false;
    if (!Array.isArray(candidates) || candidates.length > 32 || !candidates.every(candidate => object(candidate)
      && integer(candidate.attemptId) && label(candidate.state)
      && attemptView(candidate.freeze) && attemptView(candidate.verification)
      && diagnosticView(candidate.diagnostic))) return false;
    if (!Array.isArray(outcomes) || outcomes.length > 32 || !outcomes.every(outcome => object(outcome)
      && object(outcome.attempt) && attemptView(outcome.attempt) && label(outcome.outcome)
      && diagnosticView(outcome.diagnostic))) return false;
    return agents.every(agent => {
      if (!object(agent) || !integer(agent.id) || !nullableNumber(agent.parent) || !label(agent.role)
        || !label(agent.phase) || !nullableLabel(agent.lane) || !time(agent.lastActivityAt)) return false;
      return attemptView(agent.attempt);
    });
  });
}

/** Explicit opt-in only. Unknown fields are errors, never silently ignored options. */
export function parseDashboardOptIn(value: unknown): { enabled: boolean; mode: Mode; sshConfig?: string } | null {
  if (!object(value) || Object.keys(value).some(key => !['enabled', 'mode', 'sshConfig'].includes(key))
    || typeof value.enabled !== 'boolean' || value.mode !== 'ssh' && value.mode !== 'local'
    || value.sshConfig !== undefined && (typeof value.sshConfig !== 'string' || !isAbsolute(value.sshConfig) || value.sshConfig.includes('\0'))) return null;
  return value as { enabled: boolean; mode: Mode; sshConfig?: string };
}

export default function gleamDashboard(api: ExtensionAPI): void {
  let context: ExtensionContext | null = null;
  let configuration: Configuration | null = null;
  let child: ChildProcessWithoutNullStreams | null = null;
  let reconnectTimer: OwnedTimer | null = null;
  let paintTimer: OwnedTimer | null = null;
  let watchdogTimer: OwnedTimer | null = null;
  let revision = 0;
  let backoff = 1000;
  let lastFrameAt = 0;
  let closeOverlay: (() => void) | null = null;
  const repaints = new Set<() => void>();
  const state: DashboardViewState = { snapshot: null, status: 'disconnected', detail: '' };

  function repaint(): void {
    if (context && configuration) {
      if (context.mode === 'tui') {
        context.ui.setWidget(WIDGET, () => ({ render: width => renderDashboardWidget(state, width), invalidate() {} }));
      } else if (context.mode === 'rpc') {
        context.ui.setWidget(WIDGET, renderDashboardWidget(state, 100));
      }
    }
    for (const render of repaints) render();
  }

  function stopReader(clearSnapshot: boolean): void {
    revision++;
    if (context) {
      for (const timer of [reconnectTimer, paintTimer, watchdogTimer]) if (timer !== null) context.clearTimer(timer);
      context.ui.setWidget(WIDGET, undefined);
    }
    reconnectTimer = paintTimer = watchdogTimer = null;
    configuration = null;
    const previous = child;
    child = null;
    previous?.kill('SIGTERM');
    state.status = 'disconnected';
    state.detail = 'Reader disconnected; no runtime state changed.';
    if (clearSnapshot) state.snapshot = null;
    closeOverlay?.();
    closeOverlay = null;
    for (const render of repaints) render();
  }

  function schedulePaint(): void {
    if (!context || !configuration) return;
    paintTimer = context.setTimeout(() => {
      paintTimer = null;
      repaint();
      schedulePaint();
    }, 1000);
  }

  async function launch(expectedRevision: number): Promise<void> {
    const ctx = context;
    const config = configuration;
    if (!ctx || !config || expectedRevision !== revision) return;
    state.status = 'connecting';
    state.detail = `${config.mode.toUpperCase()} read-only collector connecting`;
    repaint();
    let processHandle: ChildProcessWithoutNullStreams | null = null;
    let ended = false;
    function fail(reason: string): void {
      if (ended || expectedRevision !== revision) return;
      ended = true;
      if (watchdogTimer !== null) ctx!.clearTimer(watchdogTimer);
      watchdogTimer = null;
      processHandle?.kill('SIGTERM');
      if (child === processHandle) child = null;
      state.status = 'unavailable';
      state.detail = reason; // Fixed authored text only; never child stderr or raw frame data.
      repaint();
      const delay = backoff;
      backoff = Math.min(30_000, backoff * 2);
      reconnectTimer = ctx!.setTimeout(() => {
        reconnectTimer = null;
        void launch(expectedRevision);
      }, delay);
    }
    try {
      const sourcePath = resolve(dirname(fileURLToPath(import.meta.url)), 'gleam-dashboard-snapshot.js');
      if ((await stat(sourcePath)).size > MAX_SOURCE_BYTES) throw new Error('source-bound');
      const source = await readFile(sourcePath);
      if (expectedRevision !== revision) return;
      let command: string;
      let args: string[];
      if (config.mode === 'ssh') {
        if (!(await stat(config.sshConfig)).isFile()) throw new Error('ssh-config');
        if (expectedRevision !== revision) return;
        command = 'ssh';
        args = ['-T', '-F', config.sshConfig, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
          '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2', 'pnp-ec2',
          'exec env BUN_BE_BUN=1 "$HOME/.local/state/pnp/runtime/omp/lib/omp/omp" run - --watch'];
      } else {
        command = process.env.PNP_GLEAM_BUN || process.execPath;
        if (!isAbsolute(command) || !process.env.PNP_GLEAM_BUN && !process.versions.bun) throw new Error('bun-runner');
        args = ['run', '-', '--watch'];
      }
      processHandle = spawn(command, args, { cwd: ctx.cwd, env: { ...process.env, BUN_BE_BUN: '1' }, stdio: ['pipe', 'pipe', 'pipe'] });
      child = processHandle;
      const running = processHandle;
      let pending = Buffer.alloc(0);
      running.stdout.on('data', (chunk: Buffer) => {
        if (ended || expectedRevision !== revision) return;
        // Work one line at a time; no unbounded string concatenation, logs, or stderr buffering.
        let start = 0;
        while (start < chunk.length) {
          const newline = chunk.indexOf(10, start);
          const end = newline < 0 ? chunk.length : newline;
          const part = chunk.subarray(start, end);
          if (pending.length + part.length > MAX_FRAME_BYTES) { fail('Collector frame exceeded safe size; retrying.'); return; }
          pending = pending.length ? Buffer.concat([pending, part]) : Buffer.from(part);
          if (newline < 0) break;
          start = newline + 1;
          if (!pending.length) continue;
          let frame: unknown;
          try { frame = JSON.parse(pending.toString('utf8')); } catch { fail('Collector returned invalid JSON; retrying.'); return; }
          pending = Buffer.alloc(0);
          if (!isDashboardSnapshot(frame)) { fail('Collector returned an incompatible snapshot; retrying.'); return; }
          state.snapshot = frame;
          state.status = 'live';
          state.detail = 'Observer only; source gaps are shown as unknown.';
          lastFrameAt = Date.now();
          backoff = 1000;
          repaint();
        }
      });
      running.stderr.on('data', () => {});
      running.on('error', () => fail('Reader could not start; check collector, SSH configuration, or explicit Bun runner.'));
      running.on('close', () => fail('Reader closed; retrying with last snapshot retained.'));
      running.stdin.on('error', () => fail('Collector source pipe closed; retrying.'));
      running.stdin.end(source);
      lastFrameAt = Date.now();
      function watch(): void {
        watchdogTimer = ctx!.setTimeout(() => {
          watchdogTimer = null;
          if (expectedRevision !== revision || ended) return;
          if (Date.now() - lastFrameAt > 30_000) fail('No collector frame for 30s; reconnecting.');
          else watch();
        }, 5000);
      }
      watch();
    } catch {
      fail('Reader setup unavailable; check collector source, absolute SSH config, or PNP_GLEAM_BUN.');
    }
  }

  function connect(ctx: ExtensionContext, mode: Mode, sshConfig?: string): void {
    stopReader(true);
    context = ctx;
    const selectedConfig = sshConfig ?? process.env.PNP_GLEAM_SSH_CONFIG ?? resolve(ctx.cwd, '.workdir/ec2/ssh_config');
    if (!isAbsolute(selectedConfig) || selectedConfig.includes('\0')) {
      state.status = 'unavailable';
      state.detail = 'PNP_GLEAM_SSH_CONFIG must be an absolute path.';
      ctx.ui.notify(state.detail, 'error');
      return;
    }
    configuration = { mode, sshConfig: selectedConfig };
    backoff = 1000;
    schedulePaint();
    void launch(revision);
  }

  async function show(ctx: ExtensionContext): Promise<void> {
    if (ctx.mode !== 'tui') {
      // RPC supports select, not arbitrary terminal components. Selection has no effects.
      let page = 0;
      for (;;) {
        const pages = ['Overview', ...(state.snapshot?.slots.map((slot, index) => `Held tree ${index + 1}: ${displayText(slot.gap).slice(0, 80)}`) ?? [])];
        const answer = await ctx.ui.select(renderDashboard(state, 100, page).join('\n'), [...pages, 'Close']);
        if (answer === undefined || answer === 'Close') return;
        page = pages.indexOf(answer);
      }
    }
    await ctx.ui.custom<void>((tui, _theme, _keys, done) => {
      let page = 0;
      let offset = 0;
      let lastWidth = 80;
      let lastHeight = 20;
      let closed = false;
      const request = () => tui.requestRender();
      const finish = () => { if (!closed) { closed = true; done(); } };
      closeOverlay = finish;
      repaints.add(request);
      return {
        render(width: number): string[] {
          lastWidth = width;
          lastHeight = Math.max(1, tui.terminal.rows - 6);
          page = Math.min(page, state.snapshot?.slots.length ?? 0);
          const lines = renderDashboard(state, width, page);
          offset = Math.max(0, Math.min(offset, lines.length - lastHeight));
          const header = `Gleam ${connectionLabel(state)} | ${page === 0 ? 'Overview' : `Held tree ${page}/${state.snapshot?.slots.length ?? '?'}`} | ${offset + 1}-${Math.min(offset + lastHeight, lines.length)}/${lines.length}`;
          return [truncateToWidth(header, width), ...lines.slice(offset, offset + lastHeight), truncateToWidth('Tab/Shift+Tab: tree | Up/Down/PgUp/PgDn: scroll | Esc: close', width)];
        },
        invalidate() {},
        handleInput(data: string): void {
          if (matchesKey(data, 'escape') || matchesKey(data, 'ctrl+c')) { finish(); return; }
          const pages = (state.snapshot?.slots.length ?? 0) + 1;
          if (matchesKey(data, 'tab') || matchesKey(data, 'right')) { page = (page + 1) % pages; offset = 0; }
          else if (matchesKey(data, 'shift+tab') || matchesKey(data, 'left')) { page = (page + pages - 1) % pages; offset = 0; }
          else if (matchesKey(data, 'down')) offset++;
          else if (matchesKey(data, 'up')) offset = Math.max(0, offset - 1);
          else if (matchesKey(data, 'pageDown')) offset += lastHeight;
          else if (matchesKey(data, 'pageUp')) offset = Math.max(0, offset - lastHeight);
          else if (matchesKey(data, 'home')) offset = 0;
          else if (matchesKey(data, 'end')) offset = renderDashboard(state, lastWidth, page).length;
          request();
        },
        dispose(): void { repaints.delete(request); if (closeOverlay === finish) closeOverlay = null; },
      };
    }, { overlay: true });
  }

  api.registerCommand('gleam', {
    description: 'Read-only Gleam dashboard: connect [ssh|local], refresh, disconnect, or details',
    handler: async (args, ctx) => {
      if (ctx.agent?.kind !== 'main') return;
      const parts = args.trim().split(/\s+/);
      if (!args.trim()) { await show(ctx); return; }
      if (parts[0] === 'disconnect' && parts.length === 1) { stopReader(false); return; }
      if (parts[0] === 'connect' && parts.length <= 2 && (parts[1] === undefined || parts[1] === 'ssh' || parts[1] === 'local')) {
        connect(ctx, parts[1] as Mode | undefined ?? 'ssh');
        return;
      }
      if (parts[0] === 'refresh' && parts.length === 1) {
        if (!configuration || context !== ctx && context?.cwd !== ctx.cwd) {
          ctx.ui.notify('Reader is off. Use /gleam connect [ssh|local].', 'info');
          return;
        }
        const saved = configuration;
        const retained = state.snapshot;
        connect(ctx, saved.mode, saved.sshConfig);
        state.snapshot = retained;
        repaint();
        return;
      }
      ctx.ui.notify('Usage: /gleam [connect [ssh|local] | refresh | disconnect]', 'info');
    },
  });

  api.on('session_start', async (_event, ctx) => {
    stopReader(true);
    context = ctx;
    if (ctx.agent?.kind !== 'main') return;
    const expectedRevision = revision;
    const envMode = process.env.PNP_GLEAM_DASHBOARD;
    if (envMode !== undefined) {
      if (envMode === 'ssh' || envMode === 'local') connect(ctx, envMode);
      else ctx.ui.notify('PNP_GLEAM_DASHBOARD must be ssh or local; observer remains off.', 'warning');
      return;
    }
    try {
      const path = resolve(ctx.cwd, '.omp/gleam-dashboard.json');
      if ((await stat(path)).size > 4096) throw new Error('opt-in-bound');
      const settings = parseDashboardOptIn(JSON.parse(await readFile(path, 'utf8')));
      if (!settings) throw new Error('opt-in-shape');
      if (expectedRevision === revision && settings.enabled) connect(ctx, settings.mode, settings.sshConfig);
    } catch (error) {
      if (expectedRevision === revision && (error as NodeJS.ErrnoException).code !== 'ENOENT') ctx.ui.notify('Invalid .omp/gleam-dashboard.json; observer remains off.', 'warning');
    }
  });
  api.on('session_switch', () => { stopReader(true); context = null; });
  api.on('session_branch', () => { stopReader(true); context = null; });
  api.on('session_shutdown', () => { stopReader(true); context = null; });
}
