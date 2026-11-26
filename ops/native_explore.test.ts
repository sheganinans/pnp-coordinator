import { expect, test } from 'bun:test';
import { setImmediate as nextTurn } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import type { AsyncJob, AsyncJobManager as PinnedAsyncJobManager, AsyncJobRunResult, AsyncJobType } from '@oh-my-pi/pi-coding-agent/async/job-manager';
import { attachNativeExploration, ExplorationReportRejected, type NativeExplorationFault } from './native_explore';

// Exercise the installed manager's real job.promise and onJobSettled. There is
// no Main transcript, desk, Python journal, model provider, or network here.
// Like the production host, resolve against the prepared private SDK path,
// not an ambient package manager installation.
const runtime = fileURLToPath(new URL('../.workdir/native-runtime/', import.meta.url));
const { AsyncJobManager }: { AsyncJobManager: typeof PinnedAsyncJobManager } =
  await import(Bun.resolveSync('@oh-my-pi/pi-coding-agent/async/job-manager', runtime));
const SESSION = '00000000-0000-0000-0000-000000000000';
const REPORT = { disposition: 'promising', finding: 'A supplied header entails a necessary premise.',
  first_check: 'Compare the changed bound on case zero.', limits: 'A header is not a proof procedure.' };
const structured: AsyncJobRunResult = { text: 'unparsed delivery text',
  structured: { source: 'agent', mode: 'strict', status: 'valid', data: REPORT } };

interface HeldJob {
  job: AsyncJob;
  complete(result: AsyncJobRunResult): void;
  fail(reason: Error): void;
}

function fixture(limit: number, attempts: number[], ambiguous?: number, refuseReport?: number) {
  const manager = new AsyncJobManager({ maxRunningJobs: limit, onJobComplete: () => {} });
  const active = new Map<number, { job?: string; agent?: string }>();
  const launched: number[] = [];
  const faults: NativeExplorationFault[] = [];
  const settlements: { attempt: number; job: string; outcome: string; input?: string }[] = [];
  const running = new Map<number, HeldJob>();
  function hold(type: AsyncJobType, id: string, agent?: string): HeldJob {
    const work = Promise.withResolvers<AsyncJobRunResult>();
    const jobId = manager.register(type, id, async ({ signal }) => {
      signal.addEventListener('abort', () => work.reject(signal.reason), { once: true });
      return work.promise;
    }, { id, agentId: agent });
    const job = manager.getJob(jobId);
    if (!job) throw new Error('test job did not register');
    return { job, complete: work.resolve, fail: work.reject };
  }
  const stop = () => attachNativeExploration({
    sessionId: SESSION,
    manager,
    canStart: pending => !manager.atCapacity && pending + manager.getRunningJobs().length < limit,
    report: event => { faults.push(event); },
    async command([operation, session, id, job, last], input) {
      expect(session).toBe(SESSION);
      if (operation === 'claim') {
        const attempt = active.size < 2 ? attempts.shift() : undefined;
        if (attempt === undefined) return { state: 'idle' };
        active.set(attempt, {});
        return { state: 'invoking', id: attempt, capsule: '{"question":"inert synthetic data"}' };
      }
      const attempt = Number(id);
      const row = active.get(attempt);
      if (!row) throw new Error('no pending test attempt');
      if (operation === 'record') {
        expect(job).toBe(`job-${attempt}`);
        expect(last).toBe(`Explore${attempt}`);
        Object.assign(row, { job, agent: last });
        return { state: 'running', job, agent: last };
      }
      expect(operation).toBe('settle');
      expect(job).toBe(row.job);
      if (input !== undefined && attempt === refuseReport) throw new ExplorationReportRejected();
      settlements.push({ attempt, job, outcome: last, input });
      active.delete(attempt);
      return { state: last };
    },
    async invoke(params) {
      const items = params.tasks as Record<string, unknown>[];
      expect(items).toHaveLength(1);
      expect(items[0].agent).toBe('opportunity-explorer');
      expect(items[0].tools).toBeUndefined();
      const agent = String(items[0].name);
      const attempt = Number(agent.slice('Explore'.length));
      launched.push(attempt);
      if (attempt === ambiguous) throw new Error('receipt not observed');
      const work = hold('task', `job-${attempt}`, agent);
      running.set(attempt, work);
      return { job: work.job, agent };
    },
  });
  return { manager, hold, stop, running, launched, faults, settlements, active };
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
