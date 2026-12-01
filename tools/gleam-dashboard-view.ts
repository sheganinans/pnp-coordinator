import { truncateToWidth, wrapTextWithAnsi } from '@oh-my-pi/pi-tui';
import type { AgentView, AttemptView, CandidateView, DashboardSnapshot, SlotView } from './gleam-dashboard-types';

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
  const end = slot.scopePhase === 'open' ? now : slot.workerResolvedAt;
  const runtime = slot.workerStartedAt === null || end === null ? '?'
    : slot.workerStartedAt > end ? 'clock ahead' : elapsed(end - slot.workerStartedAt);
  return `${displayText(slot.gap)} | runtime ${runtime} | ${state} | original generation ${text(slot.generation)}`;
}

function leadSummary(slot: SlotView, now: number): string {
  const roots = slot.agents.filter(agent => agent.parent === null && agent.role === 'lead');
  if (roots.length !== 1) return 'Lead state unknown / unavailable';
  const lead = roots[0];
  const attempt = lead.attempt;
  return `Lead #${lead.id} ${displayText(lead.phase)} | pending lane=${lead.phase === 'ready' ? text(lead.lane) : 'not ready'} | latest ${attempt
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

function agentCounts(agents: AgentView[]): string {
  let live = 0, running = 0, uncertain = 0, other = 0;
  for (const agent of agents) {
    if (['ready', 'waiting', 'running'].includes(agent.phase)) live++;
    else if (agent.phase === 'uncertain') uncertain++;
    else if (!['done', 'failed', 'cancelled'].includes(agent.phase)) other++;
    if (agent.phase === 'running' && agent.attempt?.phase === 'running' && agent.attempt.endedAt === null) running++;
  }
  return `live/nonterminal=${live} running=${running} uncertain=${uncertain} other=${other} total=${agents.length}`;
}

function treeCounts(slot: SlotView): string {
  if (!slot.available) return 'Agent / child counts unknown (original source unavailable)';
  return `Agents ${agentCounts(slot.agents)} | children ${agentCounts(slot.agents.filter(agent => agent.parent !== null))}`;
}

function attemptSummary(attempt: AttemptView | null): string {
  if (!attempt) return 'unknown / not recorded';
  return `#${attempt.id} ${displayText(attempt.lane)}/${displayText(attempt.phase)}`;
}

function attemptMetrics(attempt: AttemptView): string {
  const queue = attempt.queueMs === null ? '?' : `${attempt.queueMs}ms`;
  const run = attempt.runMs === null ? '?' : `${attempt.runMs}ms`;
  const peak = attempt.peakKiB === null ? '?' : `${attempt.peakKiB}KiB`;
  return `queue=${queue} run=${run} peak=${peak}`;
}

function candidateLines(candidate: CandidateView, detail: boolean): string[] {
  const diagnostic = candidate.diagnostic;
  const lines = [
    `Candidate #${candidate.attemptId} state=${displayText(candidate.state)} | freeze ${attemptSummary(candidate.freeze)} | verification ${attemptSummary(candidate.verification)}`,
    diagnostic ? `  Diagnostic kind=${displayText(diagnostic.kind)} source=${displayText(diagnostic.source)} at=${timestamp(diagnostic.at)}`
      : '  Diagnostic unknown / not recorded',
  ];
  if (detail) for (const [stage, attempt] of [['Freeze', candidate.freeze], ['Verification', candidate.verification]] as const) {
    if (attempt) lines.push(`  ${stage} started ${timestamp(attempt.startedAt)} | ended ${timestamp(attempt.endedAt)} | ${attemptMetrics(attempt)}`);
  }
  return lines;
}

function evidenceLines(slot: SlotView, detail: boolean): string[] {
  if (!detail) {
    const states = new Map<string, number>();
    const outcomes = new Map<string, number>();
    const faults: { at: number | null; lines: string[] }[] = [];
    for (const candidate of slot.candidates) {
      states.set(candidate.state, (states.get(candidate.state) ?? 0) + 1);
      if (candidate.diagnostic || ['infrastructure_fault', 'rejected'].includes(candidate.state) ||
          [candidate.freeze, candidate.verification].some(attempt => attempt && ['failed', 'uncertain'].includes(attempt.phase))) {
        const metrics = [['freeze', candidate.freeze], ['verification', candidate.verification]] as const;
        faults.push({at:candidate.diagnostic?.at ?? candidate.verification?.endedAt ?? candidate.freeze?.endedAt ?? null,
          lines:[...candidateLines(candidate, false),
            ...metrics.flatMap(([stage, attempt]) => attempt ? [`  ${stage} ${attemptMetrics(attempt)}`] : [])]});
      }
    }
    for (const outcome of slot.outcomes) {
      outcomes.set(outcome.outcome, (outcomes.get(outcome.outcome) ?? 0) + 1);
      if (outcome.diagnostic || ['infrastructure_fault', 'rejected'].includes(outcome.outcome) ||
          ['failed', 'uncertain'].includes(outcome.attempt.phase)) {
        const diagnostic = outcome.diagnostic;
        faults.push({at:diagnostic?.at ?? outcome.attempt.endedAt,
          lines:[`Attempt outcome ${attemptSummary(outcome.attempt)} outcome=${displayText(outcome.outcome)} | ${attemptMetrics(outcome.attempt)}`,
            diagnostic ? `  Diagnostic kind=${displayText(diagnostic.kind)} source=${displayText(diagnostic.source)} at=${timestamp(diagnostic.at)}`
              : '  Diagnostic unknown / not recorded']});
      }
    }
    const lines = [
      `Candidates observed=${slot.candidates.length}: ${states.size ? [...states].map(([state, n]) => `${displayText(state)}=${n}`).join(' ') : 'outcomes unknown / not recorded'} | unlinked freeze/verify outcomes=${slot.outcomes.length}${outcomes.size ? `: ${[...outcomes].map(([state, n]) => `${displayText(state)}=${n}`).join(' ')}` : ''}`,
    ];
    let latest = faults[0];
    for (const fault of faults) if (fault.at !== null && (!latest || latest.at === null || fault.at > latest.at)) latest = fault;
    if (latest) lines.push(`Fault evidence (${latest.at === null ? 'time unknown' : 'latest recorded time'}; full bounded records in detail):`, ...latest.lines);
    return lines;
  }
  const lines = [`Candidates: ${slot.candidates.length} bounded records observed${slot.candidates.length === 0 ? '; candidate outcomes unknown / not recorded' : ''}`,
    ...slot.candidates.flatMap(candidate => candidateLines(candidate, detail)),
    `Unlinked freeze/verification attempts: ${slot.outcomes.length} bounded records observed${slot.outcomes.length === 0 ? '; outcomes unknown / not recorded' : ''} (no candidate association asserted)`];
  for (const outcome of slot.outcomes) {
    const { attempt, diagnostic } = outcome;
    lines.push(`Attempt outcome ${attemptSummary(attempt)} outcome=${displayText(outcome.outcome)} | ${attemptMetrics(attempt)}`,
      diagnostic ? `  Diagnostic kind=${displayText(diagnostic.kind)} source=${displayText(diagnostic.source)} at=${timestamp(diagnostic.at)}`
        : '  Diagnostic unknown / not recorded');
    if (detail) lines.push(`  Started ${timestamp(attempt.startedAt)} | ended ${timestamp(attempt.endedAt)}`);
  }
  return lines;
}

function owningGenerationLines(snapshot: DashboardSnapshot, slot: SlotView): string[] {
  const generation = snapshot.generations.find(generation => generation.name === slot.generation);
  return [`Original owning generation ${text(slot.generation)} | ${generation?.available ? 'available' : 'UNAVAILABLE'} | paused=${fact(generation?.paused ?? null, 'yes', 'no')} | ABI ${count(generation?.abi ?? null)}`,
    `  boot ${text(generation?.bootSha256 ?? null)} | active ${text(generation?.activeSha256 ?? null)}`];
}

function agentLines(agent: AgentView, now: number): string[] {
  const lines = [`Agent #${agent.id} ${displayText(agent.role)} | parent ${agent.parent === null ? 'none / root' : `#${agent.parent}`} | phase=${displayText(agent.phase)} | pending lane=${agent.phase === 'ready' ? text(agent.lane) : 'not ready'} | activity ${age(agent.lastActivityAt, now)}`];
  const attempt = agent.attempt;
  if (!attempt) return [...lines, '  Latest attempt: unknown / not recorded (admission does not prove model success)'];
  const end = attempt.endedAt ?? now;
  lines.push(`  Latest attempt #${attempt.id} lane=${displayText(attempt.lane)} state=${displayText(attempt.phase)} elapsed=${attempt.startedAt === null ? '?' : elapsed(end - attempt.startedAt)}`,
    `  Started ${timestamp(attempt.startedAt)} | ended ${timestamp(attempt.endedAt)} | first token ${attempt.firstTokenMs === null ? '?' : `${attempt.firstTokenMs}ms`}`,
    `  Observed ${attemptMetrics(attempt)}`,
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
    ...evidenceLines(slot, true),
    `${treeCounts(slot)}; specialists do not consume additional proof slots.`,
    ...slot.agents.flatMap(agent => agentLines(agent, now)),
    ...(slot.agents.length === 0 ? ['No agent rows observed; this does not establish idle or healthy.'] : []),
    ...slot.issues.map(issue => `Unknown / limitation: ${displayText(issue)}`)];
}

/** page=0 is overview; page=1..N is each exact held grant, never a synthetic child slot. */
export function renderDashboard(state: DashboardViewState, width: number, page = 0, now = Date.now()): string[] {
  const snapshot = state.snapshot;
  const lines = [observation(state, now), `ObservedAt ${snapshot ? timestamp(snapshot.observedAt) : '?'} | read-only observer`];
  if (state.detail) lines.push(displayText(state.detail));
  if (snapshot) lines.push(stopLine(snapshot),
    `STOP checked ${timestamp(snapshot.stop.checkedAt)} | persisted reason ${text(snapshot.stop.reason)} (not proof of upstream cause)`);
  if (!snapshot) {
    lines.push('No snapshot. /gleam connect [ssh|local] starts the reader explicitly.', 'No missing value is interpreted as zero or healthy.');
  } else if (page > 0 && snapshot.slots[page - 1]) {
    const slot = snapshot.slots[page - 1];
    lines.push(...owningGenerationLines(snapshot, slot), ...slotLines(slot, now));
  } else {
    const totals = dashboardCounts(snapshot);
    const owner = snapshot.owner;
    lines.push('OVERVIEW',
      `Executing trees ${count(totals.working)}${totals.working !== null && (totals.unknown === null || totals.unknown > 0) ? ' known (others uncertain)' : ''}; held ${count(totals.held)}; charged ${count(owner.available ? owner.charged : null)}/${count(owner.available ? owner.capacity : null)}; unknown ${count(totals.unknown)}; headroom ${count(totals.headroom)}`,
      `Owner ${owner.available ? 'available' : 'UNAVAILABLE'} | PID ${count(owner.available ? owner.pid : null)} | pending takes ${count(owner.available ? owner.pendingTakes : null)} | pending operations ${count(owner.available ? owner.pendingOperations : null)}`,
      `Future admission route ${snapshot.route.available ? text(snapshot.route.active) : 'UNKNOWN'} (never replaces an existing grant\'s original generation)`,
      'HELD GRANTS (one charge per tree; Tab opens each tree)');
    for (const slot of snapshot.slots) {
      lines.push(slotLabel(slot, now), `  ${leadSummary(slot, now)}`,
        `  ${text(slot.scopePhase)} | activity ${age(slot.lastActivityAt, now)} | expiry ${timestamp(slot.lease.expiresAt)} | ACK ${slot.lease.lastAcknowledgedBeatAt === null ? 'not observed' : age(slot.lease.lastAcknowledgedBeatAt, now)}`,
        `  ${treeCounts(slot)}`,
        `  ${releaseSummary(slot)} | ${publicationSummary(slot)}`,
        ...evidenceLines(slot, false).map(line => `  ${line}`));
    }
    if (snapshot.slots.length === 0) lines.push(totals.held === 0 ? 'No held grants reported by owner.' : 'Held grants unknown / not visible.');
    if (totals.headroom !== null) lines.push(`Empty admission slots: ${totals.headroom} (capacity minus charged, which already includes pending takes; not proof of eligibility).`);
    lines.push('ORIGINAL OWNING GENERATIONS');
    const shown = new Set<string | null>();
    for (const slot of snapshot.slots) {
      if (shown.has(slot.generation)) continue;
      shown.add(slot.generation);
      lines.push(...owningGenerationLines(snapshot, slot));
    }
    if (snapshot.slots.length === 0) lines.push('No held generation bindings observed.');
    lines.push(...snapshot.issues.map(issue => `Unknown / limitation: ${displayText(issue)}`));
  }
  lines.push('Source: tools/gleam-dashboard-snapshot.js; read-only owner socket and original-generation journals.',
    'Limits: separate source reads are not atomic; unobserved facts remain unknown. No provider requests, controls, acknowledgments, or lease identities.');
  const safeWidth = Math.max(1, Math.floor(width));
  return lines.flatMap(line => wrapTextWithAnsi(line, safeWidth)).map(line => truncateToWidth(line, safeWidth));
}
