#!/usr/bin/env bun
// Read-only, one-shot projection; also runnable as source on Bun's stdin.
// Sources: intake_owner/intake_journal/intake_work, handoff, generation, store,
// runtime (loop_status), and ops-alerts.py. Paths and private identifiers stay here.
import { Database } from 'bun:sqlite';
import { createHash } from 'node:crypto';
import { readFileSync, lstatSync } from 'node:fs';
import { isAbsolute, join } from 'node:path';
import { createConnection } from 'node:net';

const OWNER_UNIT = 'pnp-gleam-desk-owner.service';
const MAX_SLOTS = 16; // Display bound, not admission capacity.
const MAX_AGENTS = 200;
const MAX_CANDIDATES = 8;
const MAX_GENERATIONS = MAX_SLOTS + 1;
const MAX_FRAME = 4 * 1024 * 1024;
const sha256 = value => createHash('sha256').update(value).digest('hex');
const integer = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
const bit = value => value === 1 ? true : value === 0 ? false : null;
const digest = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value) ? value : null;
const admissionDigest = value => typeof value === 'string' && value.startsWith('fenced:') ? digest(value.slice(7)) : digest(value);
const identity = value => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value) ? value : null;
const generationName = value => typeof value === 'string' && /^[A-Za-z0-9_.-]{1,100}$/.test(value)
  && value !== '.' && value !== '..' ? value : null;
const safeGap = value => typeof value === 'string' && /^L-[A-Za-z0-9-]{1,96}$/.test(value) ? value : 'unknown gap';
const enumValue = (value, values) => values.includes(value) ? value : 'unknown';
const AGENT_PHASES = ['ready', 'waiting', 'running', 'done', 'failed', 'cancelled', 'uncertain'];
const ATTEMPT_PHASES = ['running', 'finished', 'failed', 'cancelled', 'uncertain'];
const LANES = ['model', 'control', 'cheap', 'diagnostic', 'solver', 'build', 'freeze', 'discussion', 'verify'];
const ROLE_NAMES = ['lead', 'specialist', 'persistent', 'research_lead'];
const CANDIDATE_STATES = ['queued', 'kernel_checked', 'rejected', 'infrastructure_fault', 'cancelled', 'uncertain'];
const maximum = values => {
  const known = values.filter(value => value !== null);
  return known.length ? Math.max(...known) : null;
};
const requireValue = (condition, message) => { if (!condition) throw new Error(message); };

function text(path, limit = 65536) {
  const before = lstatSync(path);
  requireValue(before.isFile() && before.size <= limit, 'binding file unavailable');
  const bytes = readFileSync(path, 'utf8');
  const after = lstatSync(path);
  requireValue(before.dev === after.dev && before.ino === after.ino
    && before.size === after.size && before.mtimeMs === after.mtimeMs
    && Buffer.byteLength(bytes) <= limit, 'binding file changed');
  return bytes;
}

// SQL identifiers only originate in this file, never config or journal values.
const quote = value => `"${value.replaceAll('"', '""')}"`;
class Journal {
  constructor(db, label, issues) { this.db = db; this.label = label; this.issues = issues; this.tables = new Map(); }
  columns(table) {
    if (!this.tables.has(table)) {
      const columns = this.db.query(`PRAGMA table_info(${quote(table)})`).all();
      this.tables.set(table, new Set(columns.map(column => column.name)));
      if (!columns.length) this.issues.push(`${this.label}: missing table "${table}"`);
    }
    return this.tables.get(table);
  }
  has(table, columns) {
    const actual = this.columns(table);
    let complete = true;
    for (const column of columns) {
      if (!actual.has(column)) {
        complete = false;
        this.issues.push(`${this.label}: missing column "${table}.${column}"; value unknown`);
      }
    }
    return complete;
  }
  select(table, columns, where = '', params = []) {
    const actual = this.columns(table);
    this.has(table, columns);
    if (!actual.size) return null;
    const projection = columns.map(column => actual.has(column) ? quote(column) : `NULL AS ${quote(column)}`).join(',');
    return this.db.query(`SELECT ${projection} FROM ${quote(table)} ${where}`).all(...params);
  }
  all(sql, params = []) { return this.db.query(sql).all(...params); }
}

// readonly prevents creation/writes; query_only is a second fence. Never set WAL
// mode, migrate, initialize, recover, checkpoint, or call runtime journal open().
export function readJournal(path, label, issues, project) {
  let db;
  try {
    requireValue(lstatSync(path).isFile(), 'journal unavailable');
    db = new Database(path, { readonly: true, create: false });
    db.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=250; BEGIN');
    return project(new Journal(db, label, issues));
  } catch {
    issues.push(`${label}: journal unreadable or incompatible; no healthy/zero inference`);
    return null;
  } finally {
    if (db) {
      try { db.exec('ROLLBACK'); } catch { /* Read transaction only. */ }
      db.close();
    }
  }
}

// Typed event columns only. In particular, detail is never returned as a
// diagnostic or tool output. Missing/ambiguous producer events mean unknown.
function attemptView(journal, scope, agent, row, issues) {
  if (!row || !integer(row.id)) return null;
  const eventKnown = journal.has('events', ['seq', 'scope', 'agent', 'attempt', 'kind']);
  const metricEvent = kind => {
    if (!eventKnown) return null;
    const rows = journal.select('events', kind === 'started'
      ? ['queue_ms'] : ['run_ms', 'peak_kib', 'input_tokens', 'output_tokens'],
    'WHERE scope=? AND agent=? AND attempt=? AND kind=? ORDER BY seq LIMIT 2', [scope, agent, row.id, kind]);
    if (rows.length > 1) issues.push('duplicate typed attempt events; metrics unknown');
    return rows.length === 1 ? rows[0] : null;
  };
  const started = metricEvent('started'), finished = metricEvent('finished');
  const model = journal.has('model_metrics', ['attempt']) ? journal.select('model_metrics',
    ['first_token_ms', 'cached_input_tokens'], 'WHERE attempt=? LIMIT 2', [row.id]) : null;
  const metrics = model?.length === 1 ? model[0] : null;
  return { id: row.id, lane: enumValue(row.lane, LANES), phase: enumValue(row.phase, ATTEMPT_PHASES),
    startedAt: integer(row.started), endedAt: integer(row.ended),
    firstTokenMs: integer(metrics?.first_token_ms), cachedInputTokens: integer(metrics?.cached_input_tokens),
    inputTokens: integer(finished?.input_tokens), outputTokens: integer(finished?.output_tokens),
    queueMs: integer(started?.queue_ms), runMs: integer(finished?.run_ms), peakKiB: integer(finished?.peak_kib) };
}

function candidateViews(journal, scope, issues) {
  if (!journal.has('candidates', ['scope', 'digest', 'attempt', 'state'])) {
    issues.push('candidate outcomes unavailable; empty page does not establish no candidates');
    return [];
  }
  const rows = journal.select('candidates', ['digest', 'attempt', 'state'],
    'WHERE scope=? ORDER BY attempt DESC,digest LIMIT ?', [scope, MAX_CANDIDATES + 1]);
  if (rows.length > MAX_CANDIDATES) issues.push('recent candidate page truncated; older outcomes omitted');
  const attemptsKnown = journal.has('attempts', ['id', 'agent', 'lane', 'phase', 'started', 'ended'])
    && journal.has('agents', ['id', 'scope']);
  const relationKnown = attemptsKnown
    && journal.has('events', ['seq', 'scope', 'agent', 'at', 'attempt', 'kind', 'detail']);
  const results = [];
  for (const candidate of rows.slice(0, MAX_CANDIDATES)) {
    const id = integer(candidate.attempt);
    if (!id) { issues.push('candidate freeze attempt invalid; outcome unavailable'); continue; }
    const view = { attemptId: id, state: enumValue(candidate.state, CANDIDATE_STATES),
      freeze: null, verification: null, diagnostic: null };
    if (view.state === 'unknown') issues.push(`candidate freeze #${id}: unrecognized state; outcome unknown`);
    const frozen = attemptsKnown ? journal.all(
      "SELECT t.id,t.agent,t.lane,t.phase,t.started,t.ended FROM attempts AS t JOIN agents AS a ON a.id=t.agent WHERE t.id=? AND t.lane='freeze' AND a.scope=? LIMIT 2",
      [id, scope]) : [];
    if (frozen.length === 1) {
      view.freeze = attemptView(journal, scope, frozen[0].agent, frozen[0], issues);
      // console_facts.attempt_sql / store.checked_candidate: the dispatcher
      // commits verdict -> inbox delivery -> finished in this exact sequence.
      // The candidate digest stays inside the query, never in the projection.
      const verified = relationKnown && digest(candidate.digest) ? journal.all(`
        SELECT v.id,v.agent,v.lane,v.phase,v.started,v.ended,
          verdict.kind AS diagnostic_kind,verdict.at AS diagnostic_at
        FROM events AS verdict
        JOIN events AS delivery ON delivery.seq=verdict.seq+1
          AND delivery.scope=verdict.scope AND delivery.agent=verdict.agent
          AND delivery.kind='message' AND delivery.detail='from 0'
        JOIN events AS finished ON finished.seq=delivery.seq+1
          AND finished.scope=verdict.scope AND finished.agent=verdict.agent
          AND finished.kind='finished'
          AND verdict.kind='candidate_' || finished.detail
        JOIN attempts AS v ON v.id=finished.attempt AND v.id>?
          AND v.agent=verdict.agent AND v.lane='verify'
          AND v.phase='finished' AND v.ended IS NOT NULL
        JOIN agents AS a ON a.id=v.agent AND a.scope=verdict.scope
        WHERE verdict.scope=? AND verdict.agent=? AND verdict.detail=?
          AND verdict.attempt IN (0,v.id)
          AND verdict.kind IN ('candidate_kernel_checked','candidate_rejected','candidate_infrastructure_fault')
        ORDER BY v.id DESC LIMIT 2`, [id, scope, frozen[0].agent, candidate.digest]) : [];
      if (verified.length === 1) {
        view.verification = attemptView(journal, scope, verified[0].agent, verified[0], issues);
        const kind = verified[0].diagnostic_kind;
        if (['candidate_rejected', 'candidate_infrastructure_fault'].includes(kind)) {
          view.diagnostic = { kind: kind.slice('candidate_'.length), source: `events.${kind}`,
            at: integer(verified[0].diagnostic_at) };
          if (kind === 'candidate_infrastructure_fault')
            issues.push(`candidate freeze #${id}: infrastructure fault cause unknown; no typed durable cause projected`);
        }
      }
    } else issues.push(`candidate freeze #${id}: matching freeze attempt in exact scope unavailable`);
    if (!view.verification)
      issues.push(`candidate freeze #${id}: unique digest/agent/scope verification relation not observed; verification unknown`);
    results.push(view);
  }
  return results;
}

// Attempt outcomes do not assert that an artifact exists or that a verify
// belongs to a candidate. Keep them separate from the digest-bound page.
function outcomeViews(journal, scope, candidates, issues) {
  if (!journal.has('attempts', ['id', 'agent', 'lane', 'phase', 'started', 'ended'])
    || !journal.has('agents', ['id', 'scope'])) {
    issues.push('recent freeze/verify attempt outcomes unavailable');
    return [];
  }
  const rows = journal.all(`SELECT t.id,t.agent,t.lane,t.phase,t.started,t.ended
    FROM attempts AS t JOIN agents AS a ON a.id=t.agent
    WHERE a.scope=? AND t.lane IN ('freeze','verify') ORDER BY t.id DESC LIMIT ?`,
  [scope, MAX_CANDIDATES + 1]);
  if (rows.length > MAX_CANDIDATES) issues.push('recent freeze/verify attempt page truncated; older outcomes omitted');
  const represented = new Set(candidates.flatMap(candidate => [candidate.attemptId, candidate.verification?.id]));
  const eventsKnown = journal.has('events', ['seq', 'scope', 'agent', 'attempt', 'kind', 'detail', 'at']);
  const results = [];
  for (const row of rows.slice(0, MAX_CANDIDATES)) {
    if (represented.has(row.id)) continue;
    const attempt = attemptView(journal, scope, row.agent, row, issues);
    if (!attempt) { issues.push('invalid freeze/verify attempt identity; outcome unavailable'); continue; }
    // CASE is the allowlist boundary: no raw detail leaves SQLite.
    const events = eventsKnown ? journal.all(`SELECT at,
      CASE WHEN detail IN ('kernel_checked','rejected','infrastructure_fault','candidate frozen','failed','uncertain','cancelled')
        THEN detail ELSE NULL END AS outcome
      FROM events WHERE scope=? AND agent=? AND attempt=? AND kind='finished'
      ORDER BY seq LIMIT 2`, [scope, row.agent, row.id]) : [];
    const event = events.length === 1 ? events[0] : null;
    const outcome = event?.outcome ?? (['running', 'cancelled', 'uncertain', 'failed'].includes(attempt.phase) ? attempt.phase : 'unknown');
    const diagnostic = event?.outcome && ['infrastructure_fault', 'rejected', 'failed', 'uncertain', 'cancelled'].includes(outcome)
      ? { kind: outcome, source: 'events.finished', at: integer(event.at) } : null;
    if (outcome === 'unknown') issues.push(`attempt #${attempt.id}: typed freeze/verify result not recorded; cause unknown`);
    if (outcome === 'infrastructure_fault') issues.push(`attempt #${attempt.id}: infrastructure fault cause unknown; no typed durable cause projected`);
    results.push({ attempt, outcome, diagnostic });
  }
  return results;
}

function blank(now) {
  return {
    version: 1, observedAt: now,
    owner: { available: false, pid: null, armed: null, stopped: null, capacity: null,
      charged: null, pendingTakes: null, pendingOperations: null },
    stop: { marker: 'unknown', checkedAt: null, freshness: 'unknown', reason: null },
    route: { available: false, active: null }, slots: [], generations: [], issues: [],
  };
}

function discoverOwner() {
  const result = Bun.spawnSync(['systemctl', '--user', 'show', OWNER_UNIT, '-p', 'MainPID', '--value'],
    { stdout: 'pipe', stderr: 'pipe', timeout: 1500 });
  const pid = Number(result.stdout.toString().trim());
  requireValue(result.exitCode === 0 && Number.isSafeInteger(pid) && pid > 0, 'owner MainPID unavailable');
  const command = textProc(pid);
  const args = command.split('\0');
  const index = args.lastIndexOf('desk-owner');
  requireValue(index >= 0 && args[index + 2] === 'serve' && isAbsolute(args[index + 1]), 'owner command binding unavailable');
  return { pid, state: args[index + 1], command };
}
function textProc(pid) {
  const bytes = readFileSync(`/proc/${pid}/cmdline`, 'utf8');
  requireValue(bytes.length <= 65536, 'owner command unavailable');
  return bytes;
}

function readBinding(state) {
  requireValue(typeof state === 'string' && isAbsolute(state), 'owner state unavailable');
  const configRaw = text(join(state, 'intake-owner.json'));
  const config = JSON.parse(configRaw);
  requireValue(typeof config.router === 'string' && isAbsolute(config.router)
    && typeof config.stop_source === 'string' && isAbsolute(config.stop_source), 'owner config binding unavailable');
  const registryRaw = text(join(config.router, 'handoff-owner'), 4096);
  requireValue(identity(registryRaw), 'registry identity unavailable');
  const ownerRaw = text(join(config.router, '.ordinary-slot-owner'), 4096);
  const expected = JSON.stringify({ kind: 'native-desk-owner-v1', state,
    registry: registryRaw, config_sha256: sha256(configRaw) });
  requireValue(ownerRaw === expected, 'owner binding changed or mismatched');
  return { state, config, configRaw, registryRaw, ownerRaw };
}

function stopView(source, now) {
  const view = { marker: 'unknown', checkedAt: null, freshness: 'unknown', reason: null };
  try {
    const stamp = lstatSync(join(source, 'checked-at'));
    if (stamp.isFile() && stamp.size === 0) {
      view.checkedAt = Math.trunc(stamp.mtimeMs);
      const age = now - stamp.mtimeMs;
      view.freshness = age >= 0 && age <= 120000 ? 'fresh' : 'stale';
    }
  } catch { /* Missing feed is not a clear STOP. */ }
  try { lstatSync(join(source, 'STOP')); view.marker = 'present'; }
  catch (error) { if (error.code === 'ENOENT') view.marker = 'absent'; }
  return view;
}

function readOwner(binding, issues) {
  return readJournal(join(binding.state, 'intake.sqlite3'), 'owner', issues, journal => {
    const controls = journal.select('intake_control', ['singleton', 'version', 'armed', 'stopped']);
    const control = controls?.find(row => row.singleton === 1 && row.version === 1);
    requireValue(control && controls.length === 1, 'unsupported owner control');
    const owner = { available: true, pid: null, armed: bit(control.armed), stopped: bit(control.stopped),
      capacity: 5, charged: null, pendingTakes: null, pendingOperations: null };
    const leases = journal.has('intake_leases', ['lease', 'closed'])
      ? journal.select('intake_leases', ['lease', 'gap', 'issued_at', 'expires_at', 'admitted', 'terminal', 'halted', 'closed', 'release_reason'],
        'WHERE closed=0 ORDER BY rowid LIMIT ?', [MAX_SLOTS + 1]) : null;
    if (leases?.length > MAX_SLOTS) issues.push('owner: held lease display limit exceeded; slots incomplete');
    if (journal.has('intake_attempts', ['kind', 'outcome'])) {
      const [counts] = journal.all("SELECT count(*) AS pending,count(CASE WHEN kind='take' THEN 1 END) AS takes FROM intake_attempts WHERE outcome IS NULL");
      owner.pendingOperations = integer(counts.pending);
      owner.pendingTakes = integer(counts.takes);
    }
    if (journal.has('intake_leases', ['closed']) && owner.pendingTakes !== null) {
      const [counts] = journal.all('SELECT count(*) AS charged FROM intake_leases WHERE closed=0');
      owner.charged = integer(counts.charged + owner.pendingTakes);
    }
    const rows = (leases ?? []).slice(0, MAX_SLOTS).map(lease => {
      let release = null, acknowledgedBeat = null, publication = null;
      if (journal.has('intake_attempts', ['id', 'lease', 'kind'])) {
        release = journal.select('intake_attempts', ['id', 'sent', 'reply_status', 'received', 'outcome'],
          "WHERE lease=? AND kind='release' ORDER BY id DESC LIMIT 1", [lease.lease])?.[0] ?? null;
        if (journal.has('intake_attempts', ['reply_status', 'received', 'outcome', 'recovered'])) {
          // last_beat also includes recovered exact readbacks, which are NOT ACKs.
          const beats = journal.all("SELECT received,outcome FROM intake_attempts WHERE lease=? AND kind='beat' AND reply_status=200 AND recovered=0 AND outcome IS NOT NULL ORDER BY id DESC LIMIT 1", [lease.lease]);
          if (beats.length) {
            try { if (JSON.parse(beats[0].outcome)?.[0] === 'renewed') acknowledgedBeat = integer(beats[0].received); }
            catch { issues.push('owner: malformed beat outcome; acknowledgement unknown'); }
          }
        }
      }
      if (journal.has('intake_publication', ['lease'])) {
        publication = journal.select('intake_publication', ['phase', 'pr_number'], 'WHERE lease=? LIMIT 1', [lease.lease])?.[0] ?? null;
      }
      return { ...lease, release, acknowledgedBeat, publication,
        releaseKnown: journal.has('intake_attempts', ['id', 'lease', 'kind', 'sent', 'reply_status', 'received', 'outcome'])
          && journal.columns('intake_leases').has('release_reason'),
        publicationKnown: journal.has('intake_publication', ['lease', 'phase', 'pr_number']) };
    });
    return { owner, rows };
  });
}

function readRoutes(binding, rows, issues) {
  return readJournal(join(binding.config.router, 'handoff.sqlite3'), 'registry', issues, journal => {
    requireValue(journal.has('handoff_registry', ['singleton', 'identity']), 'registry schema unknown');
    const identities = journal.select('handoff_registry', ['singleton', 'identity']);
    requireValue(identities.length === 1 && identities[0].singleton === 1
      && identities[0].identity === binding.registryRaw, 'registry identity changed');
    requireValue(journal.has('handoff_grants', ['grant', 'generation', 'admission_sha256'])
      && journal.has('handoff_generations', ['generation', 'state', 'identity']), 'grant routing schema unknown');
    const grants = rows.map(row => {
      requireValue(typeof row.lease === 'string' && row.lease.length > 0 && row.lease.length <= 256, 'lease identity unavailable');
      const scope = 'lease-' + sha256(row.lease); // intake_work.admission, NOT a gap hash.
      const matches = journal.all('SELECT r.grant,r.generation,r.admission_sha256,g.state,g.identity FROM handoff_grants AS r LEFT JOIN handoff_generations AS g USING(generation) WHERE r.grant=?', [scope]);
      requireValue(matches.length <= 1, 'ambiguous original grant routing');
      return { scope, endpoint: matches[0] ?? null };
    });
    let active = null, current = null;
    if (journal.has('handoff_current', ['singleton', 'generation'])) {
      const matches = journal.all('SELECT g.generation,g.state,g.identity FROM handoff_current AS c LEFT JOIN handoff_generations AS g USING(generation) WHERE c.singleton=1');
      if (matches.length === 1 && generationName(matches[0].generation)) {
        current = matches[0]; active = current.generation;
      } else issues.push('registry: future-admission pointer unavailable');
    }
    return { grants, active, current };
  });
}

function verifyGeneration(binding, endpoint) {
  requireValue(generationName(endpoint.generation) && identity(endpoint.identity)
    && typeof endpoint.state === 'string' && isAbsolute(endpoint.state), 'generation endpoint unavailable');
  const raw = text(join(endpoint.state, 'managed-generation'), 4096);
  const marker = JSON.parse(raw);
  requireValue(marker.version === 'managed-v1' && marker.generation === endpoint.generation
    && marker.identity === endpoint.identity && marker.router === binding.config.router
    && marker.router_identity === binding.registryRaw, 'generation binding mismatched');
  return raw;
}

function readRuntime(endpoint, grants, issues) {
  return readJournal(join(endpoint.state, 'runtime.sqlite3'), `generation ${endpoint.generation}`, issues, journal => {
    const result = new Map();
    for (const grant of grants) {
      const scope = grant.scope;
      const item = { phase: null, workerStartedAt: null, workerResolvedAt: null,
        agents: [], candidates: [], outcomes: [], checked: null, activity: null, complete: true,
        fenced: grant.endpoint.admission_sha256?.startsWith('fenced:') === true, issues: [] };
      let receiptLead = null;
      if (journal.has('admission_receipts', ['grant_id', 'fingerprint', 'response'])) {
        const receipts = journal.select('admission_receipts', ['fingerprint', 'response'], 'WHERE grant_id=? LIMIT 2', [scope]);
        if (receipts.length === 1 && receipts[0].fingerprint === admissionDigest(grant.endpoint.admission_sha256)
          && typeof receipts[0].response === 'string' && Buffer.byteLength(receipts[0].response) <= 256) {
          try {
            const response = JSON.parse(receipts[0].response);
            if (response.ok === true && integer(response.data) > 0) receiptLead = response.data;
          } catch { /* An immutable receipt must decode exactly. */ }
        }
      }
      if (receiptLead === null) { item.complete = false; item.issues.push('exact original admission receipt unavailable/mismatched'); }
      if (!journal.has('scopes', ['id', 'kind', 'phase'])) { item.complete = false; result.set(scope, item); continue; }
      const scopeRows = journal.select('scopes', ['kind', 'phase'], 'WHERE id=? LIMIT 2', [scope]);
      if (scopeRows.length !== 1 || scopeRows[0].kind !== 'grant') {
        item.complete = false; item.issues.push('exact admitted grant scope unavailable'); result.set(scope, item); continue;
      }
      item.phase = enumValue(scopeRows[0].phase, ['open', 'resolved', 'closed']);
      if (item.phase === 'unknown') item.issues.push('unrecognized scope phase');
      if (!journal.has('agents', ['id', 'scope', 'parent', 'role', 'phase', 'since'])) {
        item.complete = false; result.set(scope, item); continue;
      }
      const agents = journal.select('agents', ['id', 'parent', 'role', 'phase', 'lane', 'since'],
        'WHERE scope=? ORDER BY id LIMIT ?', [scope, MAX_AGENTS + 1]);
      if (agents.length > MAX_AGENTS) { item.complete = false; item.issues.push('agent page truncated; tree incomplete'); }
      const attemptKnown = journal.has('attempts', ['id', 'agent', 'lane', 'phase', 'started', 'ended']);
      const eventsKnown = journal.has('events', ['scope', 'agent', 'at']);
      if (!attemptKnown) item.complete = false;
      for (const agent of agents.slice(0, MAX_AGENTS)) {
        if (!integer(agent.id) || integer(agent.parent) === null) { item.complete = false; continue; }
        let attempt = null;
        if (attemptKnown) {
          const latest = journal.select('attempts', ['id', 'lane', 'phase', 'started', 'ended'],
            'WHERE agent=? ORDER BY id DESC LIMIT 1', [agent.id])?.[0];
          if (latest) {
            attempt = attemptView(journal, scope, agent.id, latest, item.issues);
            if (!attempt) { item.complete = false; item.issues.push('invalid latest attempt identity'); continue; }
            if (attempt.startedAt === null || (latest.ended !== null && attempt.endedAt === null)) {
              item.complete = false; item.issues.push('attempt timestamp invalid; execution unknown');
            }
            if (attempt && (attempt.lane === 'unknown' || attempt.phase === 'unknown'))
              item.issues.push('unrecognized latest attempt lane/phase; value unknown');
          }
        }
        const eventAt = eventsKnown ? journal.all('SELECT max(at) AS at FROM events WHERE scope=? AND agent=?', [scope, agent.id])[0]?.at : null;
        item.agents.push({ id: agent.id, parent: agent.parent === 0 ? null : agent.parent,
          role: enumValue(agent.role, ROLE_NAMES), phase: enumValue(agent.phase, AGENT_PHASES),
          lane: LANES.includes(agent.lane) ? agent.lane : null,
          lastActivityAt: maximum([integer(agent.since), integer(eventAt), attempt?.startedAt ?? null, attempt?.endedAt ?? null]), attempt });
        if (!LANES.includes(agent.lane)) item.issues.push('persisted agent lane missing/unrecognized; pending lane unknown');
      }
      const roots = item.agents.filter(agent => agent.parent === null && agent.role === 'lead');
      if (roots.length !== 1 || roots[0].id !== receiptLead) {
        item.complete = false; item.issues.push('grant lead does not match its immutable admission receipt');
      } else if (journal.has('events', ['scope', 'agent', 'kind', 'at'])) {
        const created = journal.all("SELECT at FROM events WHERE scope=? AND agent=? AND kind='agent_created' LIMIT 2", [scope, receiptLead]);
        if (created.length === 1) item.workerStartedAt = integer(created[0].at);
        if (item.phase === 'resolved' || item.phase === 'closed') {
          const resolved = journal.all("SELECT at FROM events WHERE scope=? AND agent=0 AND kind='grant_resolved' LIMIT 2", [scope]);
          if (resolved.length === 1) item.workerResolvedAt = integer(resolved[0].at);
        }
      }
      if (eventsKnown) item.activity = integer(journal.all('SELECT max(at) AS at FROM events WHERE scope=?', [scope])[0]?.at);
      if (item.workerStartedAt === null) item.issues.push('worker creation timestamp unavailable/ambiguous; total runtime unknown');
      if (['resolved', 'closed'].includes(item.phase) && item.workerResolvedAt === null)
        item.issues.push('grant resolution timestamp unavailable/ambiguous; total runtime unknown');
      item.activity = maximum([item.activity, ...item.agents.map(agent => agent.lastActivityAt)]);
      if (journal.has('candidates', ['scope', 'state'])) {
        item.checked = integer(journal.all("SELECT count(*) AS n FROM candidates WHERE scope=? AND state='kernel_checked'", [scope])[0]?.n);
      }
      item.candidates = candidateViews(journal, scope, item.issues);
      item.outcomes = outcomeViews(journal, scope, item.candidates, item.issues);
      result.set(scope, item);
    }
    return result;
  });
}

// Tree execution, not admissions, charged capacity, successful model turns, or
// child count. A waiting lead with executing specialists counts exactly once.
export function workingTree(slot, runtime, generation, stop, owner, now) {
  if (slot.lease.admitted === false || slot.lease.terminal === true || slot.lease.halted === true
    || slot.lease.closed === true || (slot.lease.expiresAt !== null && slot.lease.expiresAt <= now)
    || ['queued', 'sent/unknown', 'reply/unsettled', 'confirmed'].includes(slot.release.state)
    || ['resolved', 'closed'].includes(runtime?.phase) || runtime?.fenced === true
    || owner.stopped === true || stop.marker === 'present') return false;
  if (!runtime?.complete) return null;
  const roots = runtime.agents.filter(agent => agent.parent === null && agent.role === 'lead');
  if (roots.length !== 1) return null;
  const root = roots[0];
  if (!['ready', 'waiting', 'running'].includes(root.phase)) return root.phase === 'unknown' ? null : false;
  const byId = new Map(runtime.agents.map(agent => [agent.id, agent]));
  const belongs = agent => {
    const seen = new Set();
    while (agent && !seen.has(agent.id)) {
      if (agent.id === root.id) return true;
      seen.add(agent.id); agent = byId.get(agent.parent);
    }
    return false;
  };
  if (runtime.agents.some(agent => !belongs(agent))) return null;
  // A policy pause does not cancel host.active workers (runtime.gleam:548-553).
  // Paused policy also backlogs completions: a running journal row alone then
  // cannot distinguish executing work from an already delivered completion.
  const executing = runtime.agents.some(agent => belongs(agent) && agent.phase === 'running'
    && agent.attempt?.phase === 'running' && agent.attempt.endedAt === null && agent.attempt.startedAt !== null);
  if (!executing) return runtime.agents.some(agent => agent.phase === 'unknown' || agent.attempt?.phase === 'unknown') ? null : false;
  if (slot.lease.admitted !== true || slot.lease.terminal !== false || slot.lease.halted !== false
    || slot.lease.closed !== false || slot.lease.expiresAt === null || slot.release.state !== 'none'
    || runtime.phase !== 'open' || owner.stopped !== false || stop.marker !== 'absent'
    || stop.freshness !== 'fresh' || generation?.paused !== false) return null;
  return true;
}

function slotView(row) {
  let releaseState = 'unknown';
  const release = row.release;
  if (row.releaseKnown) {
    if (release) {
      let ended = false;
      try { ended = JSON.parse(release.outcome)?.[0] === 'ended'; } catch { /* Unsettled. */ }
      releaseState = ended && [200, 410].includes(release.reply_status) ? 'confirmed'
        : release.reply_status === null ? 'sent/unknown' : 'reply/unsettled';
    } else releaseState = row.release_reason !== null ? 'queued' : 'none';
  }
  return {
    gap: safeGap(row.gap), generation: null, scopePhase: null, available: false, working: null, lastActivityAt: null,
    workerStartedAt: null, workerResolvedAt: null,
    lease: { issuedAt: integer(row.issued_at), expiresAt: integer(row.expires_at), lastAcknowledgedBeatAt: row.acknowledgedBeat,
      admitted: bit(row.admitted), terminal: bit(row.terminal), halted: bit(row.halted), closed: bit(row.closed) },
    release: { state: releaseState, replyStatus: integer(release?.reply_status), at: integer(release?.received) ?? integer(release?.sent) },
    publication: { state: row.publication ? enumValue(row.publication.phase, ['push', 'fork', 'pull', 'confirmed']) : row.publicationKnown ? 'none' : 'unknown',
      pr: integer(row.publication?.pr_number), checkedCandidates: null }, agents: [], candidates: [], outcomes: [], issues: [],
  };
}

// Host-handled loop_status is read-only even when policy is paused. Transport:
// STATE/operator.sock, 4-byte unsigned BE length, UTF-8 JSON, <=4 MiB reply.
export async function readLoopStatus({ state }) {
  return new Promise(resolve => {
    let socket, timer, done = false, size = null, received = 0;
    const chunks = [];
    const finish = value => {
      if (done) return; done = true; clearTimeout(timer); socket?.destroy(); resolve(value);
    };
    try {
      const stat = lstatSync(join(state, 'operator.sock'));
      requireValue(stat.isSocket() && stat.uid === process.getuid() && (stat.mode & 0o777) === 0o600, 'socket not private');
      socket = createConnection({ path: join(state, 'operator.sock') });
      timer = setTimeout(() => finish(null), 1500);
      socket.on('connect', () => {
        const body = Buffer.from('{"version":1,"command":"loop_status"}');
        const header = Buffer.alloc(4); header.writeUInt32BE(body.length);
        socket.write(Buffer.concat([header, body]));
      });
      socket.on('data', chunk => {
        received += chunk.length;
        if (received > MAX_FRAME + 4) return finish(null);
        chunks.push(chunk);
        // At most 4 MiB, bounded by the runtime's own transport limit.
        const bytes = Buffer.concat(chunks, received);
        if (size === null && received >= 4) { size = bytes.readUInt32BE(0); if (size > MAX_FRAME) return finish(null); }
        if (size !== null && received >= size + 4) {
          if (received !== size + 4) return finish(null);
          try { finish(JSON.parse(bytes.subarray(4).toString('utf8'))); } catch { finish(null); }
        }
      });
      socket.on('error', () => finish(null));
      socket.on('end', () => finish(null));
    } catch { finish(null); }
  });
}

/**
 * Fixture seam: inject ownerState, ownerPid, now (epoch milliseconds), and an
 * optional async status({state,generation}) returning a loop_status envelope.
 * ownerState still needs the real bound marker/config/SQLite layout; no unsafe
 * production root flags exist. null status performs no socket I/O. Production
 * discovery always uses systemd MainPID and that process's exact argv.
 */
export async function collect({ ownerState, ownerPid = null, now = Date.now(), status = null } = {}) {
  now = integer(now) ?? Date.now();
  let snapshot = blank(now), discovery = null, binding;
  snapshot.issues.push('SQLite opened-file inode stability not established; marker/route/MainPID rechecks do not prove journal identity');
  try {
    if (ownerState === undefined) { discovery = discoverOwner(); ownerState = discovery.state; ownerPid = discovery.pid; }
    binding = readBinding(ownerState);
  } catch {
    snapshot.issues.push('owner discovery/config/registry binding unavailable or changed; snapshot unknown');
    return snapshot;
  }
  const owner = readOwner(binding, snapshot.issues);
  if (!owner) return snapshot;
  snapshot.owner = { ...owner.owner, pid: integer(ownerPid) };
  snapshot.stop = stopView(binding.config.stop_source, now);
  if (snapshot.owner.stopped === true) snapshot.stop.reason = 'persistent owner STOP latch; original cause not recorded';
  else if (snapshot.owner.armed === false) snapshot.stop.reason = 'intake paused/disarmed; not evidence of upstream STOP';
  if (snapshot.stop.freshness !== 'fresh') snapshot.issues.push('STOP feed freshness unknown/stale; absent marker does not clear persistent latch');
  const routes = readRoutes(binding, owner.rows, snapshot.issues);
  snapshot.slots = owner.rows.map(slotView);
  if (!routes) return snapshot;
  snapshot.route = { available: routes.active !== null, active: routes.active };
  const endpoints = new Map();
  for (const endpoint of [routes.current, ...routes.grants.map(grant => grant.endpoint)]) {
    if (!endpoint) continue;
    const name = generationName(endpoint.generation);
    if (name) endpoints.set(name, endpoint);
  }
  const runtimeByGeneration = new Map(), markerBytes = new Map();
  const views = await Promise.all([...endpoints.values()].slice(0, MAX_GENERATIONS).map(async endpoint => {
    const view = { name: endpoint.generation, available: false, bootSha256: null, activeSha256: null, abi: null, paused: null };
    try {
      markerBytes.set(endpoint.generation, verifyGeneration(binding, endpoint));
      const grants = routes.grants.filter(grant => grant.endpoint?.generation === endpoint.generation);
      const runtime = readRuntime(endpoint, grants, snapshot.issues);
      runtimeByGeneration.set(endpoint.generation, runtime);
      view.available = runtime !== null;
      let reply = null;
      try { reply = status ? await status({ state: endpoint.state, generation: endpoint.generation }) : null; }
      catch { /* Status transport failure is not a managed binding mismatch. */ }
      const info = reply?.ok === true ? reply.data : null;
      view.bootSha256 = digest(info?.boot_sha256); view.activeSha256 = digest(info?.active_sha256);
      view.abi = integer(info?.abi); view.paused = typeof info?.paused === 'boolean' ? info.paused : null;
      if (view.paused === null || view.bootSha256 === null || view.activeSha256 === null || view.abi === null)
        snapshot.issues.push(`generation ${view.name}: loop_status unavailable/incomplete; digest/ABI/pause may be unknown`);
    } catch { snapshot.issues.push(`generation ${view.name}: exact managed binding unavailable/mismatched`); }
    return view;
  }));
  snapshot.generations = views;
  for (let index = 0; index < snapshot.slots.length; index++) {
    const slot = snapshot.slots[index], grant = routes.grants[index], endpoint = grant?.endpoint;
    slot.generation = generationName(endpoint?.generation);
    const generation = views.find(view => view.name === slot.generation);
    const runtime = runtimeByGeneration.get(slot.generation)?.get(grant?.scope);
    if (!endpoint) slot.issues.push('original handoff_grants reservation absent; future-admission pointer is not ownership');
    if (!admissionDigest(endpoint?.admission_sha256) && endpoint) slot.issues.push('original admission fingerprint unavailable');
    if (runtime) {
      slot.available = runtime.complete;
      slot.scopePhase = runtime.phase; slot.agents = runtime.agents; slot.candidates = runtime.candidates; slot.outcomes = runtime.outcomes;
      slot.lastActivityAt = runtime.activity; slot.publication.checkedCandidates = runtime.checked;
      slot.workerStartedAt = runtime.workerStartedAt; slot.workerResolvedAt = runtime.workerResolvedAt;
      slot.issues.push(...runtime.issues);
    }
    const acceptedRuntime = admissionDigest(endpoint?.admission_sha256) ? runtime : null;
    slot.working = workingTree(slot, acceptedRuntime, generation, snapshot.stop, snapshot.owner, now);
    if (!slot.available) slot.issues.push('exact runtime detail incomplete/unavailable; not healthy by omission');
    if (runtime?.fenced) slot.issues.push('original admission fenced by owner; retained charge is not execution');
    if (generation?.paused === true) slot.issues.push('policy paused; running journal may await backlogged completion, execution unknown');
    if (slot.lease.expiresAt !== null && slot.lease.expiresAt <= now) slot.issues.push('lease expired locally; not proof of confirmed desk release');
    if (slot.agents.some(agent => agent.phase === 'uncertain' || agent.attempt?.phase === 'uncertain')) slot.issues.push('uncertain attempt requires exact reconciliation, not replay');
    if (slot.lease.admitted === true && slot.agents.every(agent => !agent.attempt)) slot.issues.push('admitted does not establish a model attempt or model success');
  }
  try {
    const after = readBinding(ownerState);
    requireValue(after.configRaw === binding.configRaw && after.ownerRaw === binding.ownerRaw
      && after.registryRaw === binding.registryRaw, 'owner binding changed');
    for (const [name, raw] of markerBytes) requireValue(verifyGeneration(binding, endpoints.get(name)) === raw, 'generation binding changed');
    const afterRoutes = readRoutes(binding, owner.rows, []);
    requireValue(afterRoutes && JSON.stringify(afterRoutes.grants) === JSON.stringify(routes.grants), 'original grant binding changed');
    // The future pointer may legitimately move. Report unknown rather than a
    // stale future-admission claim; it never changes an existing grant owner.
    if (JSON.stringify(afterRoutes.current) !== JSON.stringify(routes.current)) {
      snapshot.route = { available: false, active: null }; snapshot.issues.push('future-admission pointer changed during snapshot');
    }
    if (discovery) {
      const afterOwner = discoverOwner();
      requireValue(afterOwner.pid === discovery.pid && afterOwner.command === discovery.command, 'MainPID binding changed');
    }
  } catch {
    snapshot = blank(now);
    snapshot.issues.push('owner/generation/original-grant binding changed or became unreadable during snapshot; all claims discarded');
    snapshot.issues.push('SQLite opened-file inode stability not established; marker/route/MainPID rechecks do not prove journal identity');
  }
  snapshot.issues = [...new Set(snapshot.issues)].slice(0, 128);
  for (const slot of snapshot.slots) slot.issues = [...new Set(slot.issues)].slice(0, 32);
  return snapshot;
}

export async function main(args = process.argv.slice(2)) {
  if (args.some(arg => arg !== '--watch') || args.length > 1) {
    process.stderr.write('usage: bun run gleam-dashboard-snapshot.js [--watch]\n');
    return 2;
  }
  do {
    let frame;
    try { frame = await collect({ status: readLoopStatus }); }
    catch { frame = blank(Date.now()); frame.issues.push('collector failed safely; snapshot unknown'); }
    // Await stdout drain/flush before collecting another frame; no overlapping
    // reads or unbounded queues if an SSH reader stalls. No extra model turns.
    await new Promise((resolve, reject) => process.stdout.write(JSON.stringify(frame) + '\n', error => error ? reject(error) : resolve()));
    if (!args.includes('--watch')) break;
    await Bun.sleep(10000);
  } while (true);
  return 0;
}

if (import.meta.main) process.exitCode = await main();
