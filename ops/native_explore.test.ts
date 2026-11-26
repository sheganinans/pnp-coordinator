import { expect, test } from 'bun:test';
import { setImmediate as nextTurn } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import type { AsyncJob, AsyncJobManager as PinnedAsyncJobManager, AsyncJobRunResult, AsyncJobType } from '@oh-my-pi/pi-coding-agent/async/job-manager';
import { attachNativeExploration, ExplorationReportRejected, type NativeExplorationFault, type NativeExplorationSettled } from './native_explore';

// Exercise the installed manager's real job.promise and onJobSettled. There is
// no Main transcript, desk, Python journal, model provider, or network here.
// Like the production host, resolve against the prepared private SDK path,
// not an ambient package manager installation.
const runtime = fileURLToPath(new URL('../.workdir/native-runtime/', import.meta.url));
const { AsyncJobManager }: { AsyncJobManager: typeof PinnedAsyncJobManager } =
  await import(Bun.resolveSync('@oh-my-pi/pi-coding-agent/async/job-manager', runtime));
const SESSION = '00000000-0000-0000-0000-000000000000';
const PREMISE = { finding: 'A supplied header entails a necessary premise.',
  first_check: 'Compare the changed bound on case zero.', limits: 'A header is not a proof procedure.' };
const REPORT = { disposition: 'promising', ...PREMISE };
const structured: AsyncJobRunResult = { text: 'unparsed delivery text',
  structured: { source: 'agent', mode: 'strict', status: 'valid', data: REPORT } };

interface HeldJob {
  job: AsyncJob;
  complete(result: AsyncJobRunResult): void;
  fail(reason: Error): void;
}

function fixture(limit: number, attempts: number[], ambiguous?: number, refuseReport?: number,
    execution?: { attempts: number[]; route?: [number, NativeExplorationSettled['route']];
      stale?: boolean; lead?: 'dead' | 'unknown' }) {
  const manager = new AsyncJobManager({ maxRunningJobs: limit, onJobComplete: () => {} });
  const active = new Map<number, { job?: string; agent?: string }>();
  const launched: number[] = [];
  const faults: NativeExplorationFault[] = [];
  const routed: NativeExplorationSettled[] = [];
  const resolved: number[] = [];
  const delivered: string[] = [];
  manager.registerDeliverySink('Main', job => { delivered.push(job); });
  const executing = new Set(execution?.attempts);
  const settlements: { attempt: number; job: string; outcome: string; input?: string }[] = [];
  const running = new Map<number, HeldJob>();
  function hold(type: AsyncJobType, id: string, agent?: string): HeldJob {
    const work = Promise.withResolvers<AsyncJobRunResult>();
    const jobId = manager.register(type, id, async ({ signal }) => {
      signal.addEventListener('abort', () => work.reject(signal.reason), { once: true });
      return work.promise;
    }, { id, agentId: agent, ownerId: 'Main' });
    const job = manager.getJob(jobId);
    if (!job) throw new Error('test job did not register');
    return { job, complete: work.resolve, fail: work.reject };
  }
  const stop = () => attachNativeExploration({
    sessionId: SESSION,
    manager,
    execute: execution && {
      async leadIsCurrent(route) {
        expect(route).toEqual(execution.route?.[1]);
        if (execution.lead === 'unknown') throw new Error('lead lookup was not observed');
        return execution.lead !== 'dead';
      },
      settled: event => { routed.push(event); },
    },
    canStart: pending => !manager.atCapacity && pending + manager.getRunningJobs().length < limit,
    report: event => { faults.push(event); },
    async command([operation, session, id, job, last], input) {
      expect(session).toBe(SESSION);
      if (operation === 'claim') {
        expect(id).toBe('--lane');
        expect(job === 'scout' || job === 'execute').toBe(true);
        const helper = job === 'execute';
        let occupied = 0;
        for (const attempt of active.keys()) if (executing.has(attempt) === helper) occupied++;
        const attempt = occupied < (helper ? 3 : 2) ? (helper ? execution?.attempts : attempts)?.shift() : undefined;
        if (attempt === undefined) return { state: 'idle' };
        active.set(attempt, {});
        return { state: 'invoking', id: attempt, capsule: helper ? JSON.stringify(PREMISE) : '{"question":"inert synthetic data"}',
          ...(execution?.route?.[0] === attempt ? { route: execution.route[1] } : {}) };
      }
      const attempt = Number(id);
      const row = active.get(attempt);
      if (!row) throw new Error('no pending test attempt');
      if (operation === 'resolve') {
        expect(row).toEqual({});
        expect(job).toBe('Lead no longer active before invocation.');
        resolved.push(attempt);
        active.delete(attempt);
        return { state: 'resolved' };
      }
      if (operation === 'record') {
        expect(job).toBe(`job-${attempt}`);
        expect(last).toBe(`${executing.has(attempt) ? 'Helper' : 'Explore'}${attempt}`);
        Object.assign(row, { job, agent: last });
        return { state: 'running', job, agent: last };
      }
      expect(operation).toBe('settle');
      expect(job).toBe(row.job);
      if (input !== undefined && attempt === refuseReport) throw new ExplorationReportRejected();
      settlements.push({ attempt, job, outcome: last, input });
      active.delete(attempt);
      return { state: last, ...(!execution?.stale && execution?.route?.[0] === attempt ? { route: execution.route[1] } : {}) };
    },
    async invoke(params) {
      const items = params.tasks as Record<string, unknown>[];
      expect(items).toHaveLength(1);
      const helper = String(items[0].name).startsWith('Helper');
      expect(items[0].agent).toBe(helper ? 'opportunity-helper' : 'opportunity-explorer');
      expect(items[0].schemaMode).toBe('strict');
      expect(items[0].tools).toBeUndefined();
      expect(items[0].attachments).toBeUndefined();
      if (execution?.route) {
        const paramsText = JSON.stringify(params);
        expect(paramsText).not.toContain(execution.route[1].run);
        expect(paramsText).not.toContain('"revision"');
      }
      const agent = String(items[0].name);
      const attempt = Number(agent.slice(helper ? 'Helper'.length : 'Explore'.length));
      expect(executing.has(attempt)).toBe(helper);
      launched.push(attempt);
      if (attempt === ambiguous) throw new Error('receipt not observed');
      const work = hold('task', `job-${attempt}`, agent);
      running.set(attempt, work);
      return { job: work.job, agent };
    },
  });
  return { manager, hold, stop, running, launched, faults, settlements, active, routed, delivered, resolved };
}

test('native settlement refills one of two peer slots while a proof runs', async () => {
  const lane = fixture(4, [1, 2, 3]);
  const proof = lane.hold('task', 'Proof');
  const detach = lane.stop();
  try {
    await nextTurn();
    expect(lane.launched).toEqual([1, 2]);
    expect(lane.active.size).toBe(2);
    lane.running.get(1)!.complete(structured);
    // All in-memory commands and SDK settlement callbacks finish before the
    // next turn; this refill must not wait for the one-second polling timer.
    await nextTurn();
    expect(lane.launched).toEqual([1, 2, 3]);
    expect(lane.active.size).toBe(2);
    expect(lane.settlements).toEqual([{ attempt: 1, job: 'job-1', outcome: 'completed', input: JSON.stringify(REPORT) }]);
    expect(proof.job.status).toBe('running');
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test('five ordinary jobs coexist with two scouts and three helpers; helper settlement refills immediately', async () => {
  const route = { run: '/private/run-not-for-the-model', revision: 7 };
  const lane = fixture(10, [1, 2, 3], undefined, undefined, { attempts: [4, 5, 6, 7], route: [4, route] });
  const proof = Array.from({ length: 5 }, (_, i) => lane.hold('task', `Proof${i}`));
  const detach = lane.stop();
  try {
    await nextTurn();
    expect([...lane.launched].sort((a, b) => a - b)).toEqual([1, 2, 4, 5, 6]);
    expect(lane.manager.atCapacity).toBe(true);
    expect(lane.active.size).toBe(5);
    expect(proof.every(({ job }) => job.status === 'running')).toBe(true);
    lane.running.get(4)!.complete(structured);
    await nextTurn();
    expect([...lane.launched].sort((a, b) => a - b)).toEqual([1, 2, 4, 5, 6, 7]);
    expect(lane.manager.atCapacity).toBe(true);
    expect(lane.active.size).toBe(5);
    expect(lane.settlements).toEqual([{ attempt: 4, job: 'job-4', outcome: 'completed', input: JSON.stringify(REPORT) }]);
    expect(lane.routed).toEqual([{ attempt: 4, job: 'job-4', agent: 'Helper4', outcome: 'completed', route }]);
    expect(lane.delivered).not.toContain('job-4');
    expect(lane.faults).toEqual([]);
    expect(proof.every(({ job }) => job.status === 'running')).toBe(true);
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test('lanes share the last manager slot; execution may fill it but never routes a stale request', async () => {
  const lane = fixture(6, [1, 3], undefined, undefined, {
    attempts: [2], route: [2, { run: '/private/stale-run', revision: 0 }], stale: true,
  });
  for (let i = 0; i < 5; i++) lane.hold('task', `Proof${i}`);
  const detach = lane.stop();
  try {
    await nextTurn();
    expect(lane.launched).toEqual([1]);
    expect([...lane.active.keys()]).toEqual([1]);
    lane.running.get(1)!.complete(structured);
    await nextTurn();
    expect(lane.launched).toEqual([1, 2]);
    expect(lane.delivered).toContain('job-1');
    lane.running.get(2)!.complete(structured);
    await nextTurn();
    expect(lane.launched).toEqual([1, 2, 3]);
    expect(lane.routed).toEqual([]);
    expect(lane.delivered).not.toContain('job-2');
    expect(lane.settlements.map(({ attempt }) => attempt)).toEqual([1, 2]);
    expect(lane.faults).toEqual([]);
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test.each(['dead', 'unknown'] as const)('a %s held lead never starts a helper; only positive loss resolves', async lead => {
  const lane = fixture(4, [], undefined, undefined, {
    attempts: [1, 2], route: [1, { run: '/private/held-run', revision: 0 }], lead,
  });
  const detach = lane.stop();
  try {
    await nextTurn();
    expect(lane.running.has(1)).toBe(false);
    if (lead === 'dead') {
      expect(lane.resolved).toEqual([1]);
      expect(lane.launched).toEqual([2]);
      expect([...lane.active.keys()]).toEqual([2]);
      expect(lane.faults).toEqual([]);
    } else {
      expect(lane.resolved).toEqual([]);
      expect(lane.launched).toEqual([]);
      expect(lane.active.get(1)).toEqual({});
      expect(lane.faults).toEqual([{ operation: 'explore-invoke', attempt: 1 }]);
    }
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test('a full manager wakes on an unrelated job settling, but grants only available capacity', async () => {
  const lane = fixture(2, [1, 2]);
  const proof = lane.hold('task', 'Proof');
  const other = lane.hold('bash', 'Other');
  const detach = lane.stop();
  try {
    await nextTurn();
    expect(lane.launched).toEqual([]);
    expect(lane.active.size).toBe(0);
    other.complete({ text: 'unrelated' });
    await nextTurn();
    expect(lane.launched).toEqual([1]);
    expect(lane.active.size).toBe(1);
    expect(proof.job.status).toBe('running');
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test('ambiguous invocation stays reserved; report-only refusal loses evidence, not terminal state', async () => {
  const lane = fixture(4, [1, 2, 3], 1, 2);
  const detach = lane.stop();
  try {
    await nextTurn();
    expect(lane.launched).toEqual([1, 2]);
    expect(lane.active.get(1)).toEqual({});
    lane.running.get(2)!.complete(structured);
    await nextTurn();
    expect(lane.launched).toEqual([1, 2, 3]);
    expect(lane.active.get(1)).toEqual({});
    expect(lane.settlements).toEqual([{ attempt: 2, job: 'job-2', outcome: 'completed', input: undefined }]);
    expect(lane.faults).toEqual([{ operation: 'explore-invoke', attempt: 1 },
      { operation: 'explore-result', attempt: 2, job: 'job-2', agent: 'Explore2' }]);
    lane.running.get(3)!.fail(new Error('terminal SDK failure'));
    await nextTurn();
    expect(lane.settlements[1]).toEqual({ attempt: 3, job: 'job-3', outcome: 'failed', input: undefined });
    expect(lane.active.get(1)).toEqual({});
  } finally {
    await detach();
    await lane.manager.dispose();
  }
});

test('detaching while a durable claim has no observed reply never invokes task', async () => {
  const response = Promise.withResolvers<unknown>();
  let calls = 0;
  const faults: NativeExplorationFault[] = [];
  const manager = new AsyncJobManager({});
  const detach = attachNativeExploration({
    sessionId: SESSION, manager, canStart: () => true,
    report: event => { faults.push(event); },
    command: () => response.promise,
    async invoke() { calls++; throw new Error('should not start'); },
  });
  const closed = detach();
  response.resolve({ state: 'invoking', id: 1, capsule: 'inert' });
  try {
    await closed;
    expect(calls).toBe(0);
    expect(faults).toEqual([{ operation: 'explore-invoke', attempt: 1 }]);
  } finally {
    await manager.dispose();
  }
});
