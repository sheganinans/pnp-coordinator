import { truncateToWidth, wrapTextWithAnsi } from '@oh-my-pi/pi-tui';
import type { AgentView, DashboardSnapshot, SlotView } from './gleam-dashboard-types';

export interface DashboardViewState {
  snapshot: DashboardSnapshot | null;
  status: 'disconnected' | 'connecting' | 'live' | 'unavailable';
  detail: string;
}

export const STALE_AFTER_MS = 15_000;

// Never render terminal control sequences, lease identities, or credential-like tokens.
export function displayText(value: string): string {
  return value.replace(/[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g, ' ')
    .replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, '[redacted]')
    .replace(/\b(?:sk-|gh[pousr]_|github_pat_)[a-zA-Z0-9_-]+/g, '[redacted]')
    .replace(/\b(?:bearer|api[_-]?key|token|secret|password|lease[_-]?(?:id|uuid))\s*[:= ]\s*\S+/gi, '[redacted]')
    .slice(0, 1024);
}

const count = (value: number | null) => value === null ? '?' : String(value);
const fact = (value: boolean | null, yes: string, no: string) => value === null ? '?' : value ? yes : no;
const text = (value: string | null) => value === null ? '?' : displayText(value);
export function elapsed(ms: number | null): string {
  if (ms === null || ms < 0) return '?';
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m${seconds % 60}s`;
  return `${Math.floor(minutes / 60)}h${minutes % 60}m`;
}
const age = (at: number | null, now: number) => at === null ? '?' : at > now ? 'clock ahead' : `${elapsed(now - at)} ago`;
const timestamp = (at: number | null) => at === null ? '?' : new Date(at).toISOString();

export function dashboardCounts(snapshot: DashboardSnapshot): { working: number | null; unknown: number | null; held: number | null; headroom: number | null } {
  const charged = snapshot.owner.available ? snapshot.owner.charged : null;
  const pending = snapshot.owner.available ? snapshot.owner.pendingTakes : null;
  const held = charged === null || pending === null || pending > charged ? null : charged - pending;
  const known = snapshot.slots.filter(slot => slot.available && slot.working !== null);
  const working = snapshot.owner.available ? known.filter(slot => slot.working === true).length : null;
  const unknown = held === null ? null : Math.max(0, held - known.length);
  const capacity = snapshot.owner.available ? snapshot.owner.capacity : null;
  return { working, unknown, held, headroom: capacity === null || charged === null ? null : Math.max(0, capacity - charged) };
}

function stopLine(snapshot: DashboardSnapshot): string {
  const owner = snapshot.owner;
  const paused = snapshot.generations.filter(gen => gen.paused === true).map(gen => displayText(gen.name));
  const unknownPause = snapshot.generations.some(gen => !gen.available || gen.paused === null);
  return `STOP marker=${snapshot.stop.marker} (${snapshot.stop.freshness}); latch=${fact(owner.available ? owner.stopped : null, 'SET', 'clear')}; armed=${fact(owner.available ? owner.armed : null, 'yes', 'no')}; pause=${paused.length ? paused.join(', ') : unknownPause ? '?' : snapshot.generations.length ? 'none' : '?'}`;
}

export function connectionLabel(state: DashboardViewState, now = Date.now()): string {
  const snapshot = state.snapshot;
  const stale = snapshot !== null && (now - snapshot.observedAt > STALE_AFTER_MS || snapshot.observedAt > now);
  return state.status === 'live' ? stale ? 'STALE' : 'LIVE' : state.status.toUpperCase();
}

function observation(state: DashboardViewState, now: number): string {
  const snapshot = state.snapshot;
  return `Gleam ${connectionLabel(state, now)} | observed ${snapshot ? age(snapshot.observedAt, now) : 'never'}${state.status !== 'live' && snapshot ? ' (last snapshot retained)' : ''}`;
}

export function renderDashboardWidget(state: DashboardViewState, width: number, now = Date.now()): string[] {
  const snapshot = state.snapshot;
  const lines = [observation(state, now)];
  if (snapshot) {
    const totals = dashboardCounts(snapshot);
    lines.push(`Executing ${count(totals.working)}${totals.working !== null && (totals.unknown === null || totals.unknown > 0) ? ' known' : ''} | held ${count(totals.held)} | charged ${count(snapshot.owner.available ? snapshot.owner.charged : null)}/${count(snapshot.owner.available ? snapshot.owner.capacity : null)} | unknown ${count(totals.unknown)} | headroom ${count(totals.headroom)}`);
    lines.push(stopLine(snapshot));
    lines.push(`ObservedAt ${timestamp(snapshot.observedAt)} | /gleam details`);
  } else lines.push('Executing ? | held ? | unknown ? | /gleam connect');
  if (state.detail) lines.push(displayText(state.detail));
  return lines.slice(0, 5).map(line => truncateToWidth(line, width));
}

function slotLabel(slot: SlotView, now: number): string {
  let state: string;
  if (slot.lease.closed === true) state = 'CLOSED';
  else if (slot.lease.terminal === true) state = 'LEASE ENDED / CLOSE PENDING';
  else if (slot.lease.halted === true) state = 'HALTED';
  else if (slot.lease.expiresAt !== null && slot.lease.expiresAt <= now) state = 'EXPIRY ELAPSED';
  else if (slot.release.state !== 'none' && slot.release.state !== 'unknown') state = `RELEASE ${displayText(slot.release.state).toUpperCase()}`;
  else if (!slot.available) state = 'STATE UNAVAILABLE';
  else if (slot.scopePhase === 'resolved' || slot.scopePhase === 'closed') state = 'SCOPE RESOLVED';
  else if (slot.working === true) {
    const lanes = [...new Set(slot.agents.filter(agent => agent.phase === 'running' &&
      agent.attempt?.phase === 'running' && agent.attempt.endedAt === null).map(agent => displayText(agent.attempt!.lane)))];
    state = `EXECUTING${lanes.length ? ` ${lanes.join('+')}` : ''}`;
  } else if (slot.working === null) state = 'EXECUTION UNKNOWN';
  else if (slot.agents.some(agent => agent.phase === 'uncertain' || agent.attempt?.phase === 'uncertain')) state = 'UNCERTAIN';
  else {
    const roots = slot.agents.filter(agent => agent.parent === null && agent.role === 'lead');
    const phase = roots.length === 1 ? roots[0].phase : null;
    state = phase === 'waiting' && (slot.publication.checkedCandidates ?? 0) > 0 && slot.publication.state === 'none'
      ? 'WAITING PUBLICATION (CHECKED)'
      : phase && ['waiting', 'ready', 'failed', 'cancelled', 'done'].includes(phase) ? `LEAD ${phase.toUpperCase()}` : 'NO EXECUTION CONFIRMED';
  }
  return `${displayText(slot.gap)} | ${state} | original generation ${text(slot.generation)}`;
}

function leadSummary(slot: SlotView, now: number): string {
  const roots = slot.agents.filter(agent => agent.parent === null && agent.role === 'lead');
  if (roots.length !== 1) return 'Lead state unknown / unavailable';
  const lead = roots[0];
  const attempt = lead.attempt;
  return `Lead #${lead.id} ${displayText(lead.phase)} | latest ${attempt
    ? `#${attempt.id} ${displayText(attempt.lane)}/${displayText(attempt.phase)} | ${attempt.endedAt === null
      ? `started ${age(attempt.startedAt, now)}` : `ended ${age(attempt.endedAt, now)}`}`
    : 'no attempt recorded'}`;
}

function releaseSummary(slot: SlotView): string {
  return `release=${displayText(slot.release.state)}${slot.release.state === 'none' || slot.release.state === 'queued'
    ? '' : ` reply=${slot.release.replyStatus === null ? 'unconfirmed' : slot.release.replyStatus}`}`;
}

function publicationSummary(slot: SlotView): string {
  const state = slot.publication.state === 'none' && (slot.publication.checkedCandidates ?? 0) > 0
    ? 'not started (checked candidate available; preflight cause not recorded)' : displayText(slot.publication.state);
  return `publication=${state}${slot.publication.pr !== null
    ? ` PR=${slot.publication.pr}` : slot.publication.state === 'confirmed' ? ' PR=?' : ''} | checked candidates=${count(slot.publication.checkedCandidates)}`;
}

function agentLines(agent: AgentView, now: number): string[] {
  const lines = [`Agent #${agent.id} ${displayText(agent.role)} | parent ${agent.parent === null ? 'none / root' : `#${agent.parent}`} | ${displayText(agent.phase)} | activity ${age(agent.lastActivityAt, now)}`];
  const attempt = agent.attempt;
  if (!attempt) return [...lines, '  Latest attempt: unknown / not recorded (admission does not prove model success)'];
  const end = attempt.endedAt ?? now;
  lines.push(`  Latest attempt #${attempt.id} lane=${displayText(attempt.lane)} state=${displayText(attempt.phase)} elapsed=${attempt.startedAt === null ? '?' : elapsed(end - attempt.startedAt)}`,
    `  Started ${timestamp(attempt.startedAt)} | ended ${timestamp(attempt.endedAt)} | first token ${attempt.firstTokenMs === null ? '?' : `${attempt.firstTokenMs}ms`}`,
    `  Tokens input=${count(attempt.inputTokens)} output=${count(attempt.outputTokens)} cached input=${count(attempt.cachedInputTokens)}`);
  return lines;
}

function slotLines(slot: SlotView, now: number): string[] {
  const lease = slot.lease;
  return [slotLabel(slot, now),
    `Scope ${text(slot.scopePhase)} | source ${slot.available ? 'available' : 'UNAVAILABLE'} | last activity ${age(slot.lastActivityAt, now)}`,
    `Lease issued ${timestamp(lease.issuedAt)} | expires ${timestamp(lease.expiresAt)}${lease.expiresAt === null ? '' : lease.expiresAt <= now ? ' (EXPIRED)' : ` (in ${elapsed(lease.expiresAt - now)})`}`,
    lease.lastAcknowledgedBeatAt === null ? 'Direct renewal ACK not observed; unknown is not a failed renewal.' :
      `Latest ACKed beat ${timestamp(lease.lastAcknowledgedBeatAt)} (${age(lease.lastAcknowledgedBeatAt, now)})`,
    `Admitted=${fact(lease.admitted, 'yes', 'no')} terminal=${fact(lease.terminal, 'yes', 'no')} halted=${fact(lease.halted, 'yes', 'no')} closed=${fact(lease.closed, 'yes', 'no')}`,
    `${releaseSummary(slot)}${slot.release.at === null ? '' : ` | observed at ${timestamp(slot.release.at)}`}`,
    'A queued, sent, or uncertain release is not confirmed closure; owner charge remains authoritative.',
    publicationSummary(slot),
    `Agent tree: ${slot.agents.length} observed; specialists do not consume additional proof slots.`,
    ...slot.agents.flatMap(agent => agentLines(agent, now)),
    ...(slot.agents.length === 0 ? ['No agent rows observed; this does not establish idle or healthy.'] : []),
    ...slot.issues.map(issue => `Unknown / limitation: ${displayText(issue)}`)];
}

/** page=0 is overview; page=1..N is each exact held grant, never a synthetic child slot. */
export function renderDashboard(state: DashboardViewState, width: number, page = 0, now = Date.now()): string[] {
  const snapshot = state.snapshot;
  const lines = [observation(state, now), `ObservedAt ${snapshot ? timestamp(snapshot.observedAt) : '?'} | read-only observer`];
  if (state.detail) lines.push(displayText(state.detail));
  if (!snapshot) {
    lines.push('No snapshot. /gleam connect [ssh|local] starts the reader explicitly.', 'No missing value is interpreted as zero or healthy.');
  } else if (page > 0 && snapshot.slots[page - 1]) {
    lines.push(...slotLines(snapshot.slots[page - 1], now));
  } else {
    const totals = dashboardCounts(snapshot);
    const owner = snapshot.owner;
    lines.push('OVERVIEW',
      `Executing trees ${count(totals.working)}${totals.working !== null && (totals.unknown === null || totals.unknown > 0) ? ' known (others uncertain)' : ''}; held ${count(totals.held)}; charged ${count(owner.available ? owner.charged : null)}/${count(owner.available ? owner.capacity : null)}; unknown ${count(totals.unknown)}; headroom ${count(totals.headroom)}`,
      `Owner ${owner.available ? 'available' : 'UNAVAILABLE'} | PID ${count(owner.available ? owner.pid : null)} | pending takes ${count(owner.available ? owner.pendingTakes : null)} | pending operations ${count(owner.available ? owner.pendingOperations : null)}`,
      stopLine(snapshot), `STOP checked ${timestamp(snapshot.stop.checkedAt)} | persisted reason ${text(snapshot.stop.reason)} (not proof of upstream cause)`,
      `Future admission route ${snapshot.route.available ? text(snapshot.route.active) : 'UNKNOWN'} (never replaces an existing grant\'s original generation)`,
      'HELD GRANTS (one charge per tree; Tab opens each tree)');
    for (const slot of snapshot.slots) {
      lines.push(slotLabel(slot, now), `  ${leadSummary(slot, now)}`,
        `  ${text(slot.scopePhase)} | activity ${age(slot.lastActivityAt, now)} | ${slot.agents.length} agents | expiry ${timestamp(slot.lease.expiresAt)} | ACK ${slot.lease.lastAcknowledgedBeatAt === null ? 'not observed' : age(slot.lease.lastAcknowledgedBeatAt, now)}`,
        `  ${releaseSummary(slot)} | ${publicationSummary(slot)}`);
    }
    if (snapshot.slots.length === 0) lines.push(totals.held === 0 ? 'No held grants reported by owner.' : 'Held grants unknown / not visible.');
    if (totals.headroom !== null) lines.push(`Empty admission slots: ${totals.headroom} (capacity minus charged, which already includes pending takes; not proof of eligibility).`);
    lines.push('GENERATIONS');
    for (const generation of snapshot.generations) lines.push(`${displayText(generation.name)} | ${generation.available ? 'available' : 'UNAVAILABLE'} | paused=${fact(generation.paused, 'yes', 'no')} | ABI ${count(generation.abi)}`,
      `  boot ${text(generation.bootSha256)} | active ${text(generation.activeSha256)}`);
    lines.push(...snapshot.issues.map(issue => `Unknown / limitation: ${displayText(issue)}`));
  }
  lines.push('Source: tools/gleam-dashboard-snapshot.js; read-only owner socket and original-generation journals.',
    'Limits: separate source reads are not atomic; unobserved facts remain unknown. No provider requests, controls, acknowledgments, or lease identities.');
  const safeWidth = Math.max(1, Math.floor(width));
  return lines.flatMap(line => wrapTextWithAnsi(line, safeWidth)).map(line => truncateToWidth(line, safeWidth));
}
