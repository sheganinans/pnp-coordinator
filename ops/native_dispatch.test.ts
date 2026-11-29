import { expect, test } from 'bun:test';
import { execFileSync } from 'node:child_process';
import { mkdtemp, mkdir, rm, writeFile, rename } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import type { AgentSession } from '@oh-my-pi/pi-coding-agent';
import type { AgentSessionHandle } from '@oh-my-pi/pi-coding-agent/session/agent-session-handle';
import type { AsyncJobRunResult } from '@oh-my-pi/pi-coding-agent/async/job-manager';
import { attachNativeDispatch, type NativeDispatchReport } from './native_dispatch';

const repo = fileURLToPath(new URL('../', import.meta.url));
const sdk = (name: string) => import(Bun.resolveSync(`@oh-my-pi/pi-coding-agent${name}`, join(repo, '.workdir/native-runtime')));
const [{ MAIN_AGENT_ID }, { AsyncJobManager }, { Settings }, { AgentRegistry }] = await Promise.all([
  sdk(''), sdk('/async/job-manager'), sdk('/config/settings'), sdk('/registry/agent-registry'),
]);
const SESSION = '10000000-0000-0000-0000-000000000000';

// Both subprocesses are production CLIs; the wrappers only select a temporary journal and fixed clock.
const prefix = `import sys,json,os\nfrom pathlib import Path\nsys.path.insert(0,${JSON.stringify(repo)})\nos.umask(0o077)\nwork=Path.cwd()/'.workdir'\nnow=1700000000\n`;
const fixture = `${prefix}
from uuid import UUID
from datetime import datetime, timezone
import desk, lifecycle, lead_tools
command,*args=sys.argv[1:]
if command=='grant':
    i,ttl=map(int,args)
    gap=f'L-meta-{i}'; stem=f'L_meta_{i}'; token=str(UUID(int=i))
    auth=dict(handle=desk.HANDLE,retired=[],handoff='offline native fixture',not_before=0)
    (work/'authority.json').write_text(json.dumps(auth))
    run=work/'runs'/f'{gap}-100-new'
    (run/'scratch').mkdir(parents=True)
    receipt={'gap':{'id':gap,'module':f'PEqualNP.Outside.{stem}','file':f'lean/PEqualNP/Outside/{stem}.lean','statement':'True','imports':[]},'lease':{'id':token,'expires_at':datetime.fromtimestamp(now+ttl,timezone.utc).isoformat()}}
    with desk.writer(work) as db, db:
        desk.apply_reply(db,{'action':'next'},desk.Reply(200,None,json.dumps(receipt).encode()),now,auth,now)
        db.execute('UPDATE intake SET armed=1')
    lifecycle.issue(work,gap,token,run,'a'*40,now)
    print(json.dumps(str(run)))
elif command=='mount':
    lead_tools.tool=lambda fn,**kwargs:None
    print(json.dumps(lead_tools.mount_lead(args[0],work=work)))
elif command=='finish':
    cap=lifecycle.mount_token(work,args[0])
    for _ in range(2):
        lifecycle.finish(work,cap,'other','same exact decision',now)
    with desk.writer(work) as db:
        print(json.dumps(db.execute('SELECT count(*) FROM release_queue').fetchone()[0]))
elif command=='claims':
    with desk.writer(work) as db:
        print(json.dumps([list(r) for r in db.execute('SELECT l.gap,n.phase,n.attempt,n.job,n.policy_revision FROM native_dispatch n JOIN lease l ON l.id=n.lease ORDER BY l.gap')]))
elif command=='settle':
    with desk.writer(work) as db, db:
        db.execute('UPDATE lease SET closed=? WHERE id=?', (now, str(UUID(int=int(args[0])))))
    print('null')
`;

async function until(condition: () => boolean) {
  const end = performance.now() + 7000;
  while (!condition()) {
    if (performance.now() >= end) throw new Error('expected native event did not arrive');
    await sleep(20);
  }
}

test('native policy A→B→invalid→A keeps exact jobs, claims, and closeout', async () => {
  const root = await mkdtemp(join(tmpdir(), 'pnp-native-policy-'));
  const python = 'python3';
  const sessionFile = join(root, 'main.jsonl');
  const revisions: string[] = [];
  const reports: NativeDispatchReport[] = [];
  const invoked: { id: string; text: string; scope: string }[] = [];
  const pinnedInvocations: string[] = [];
  const pinObjects = new WeakSet<object>();
  const ossGate = new AbortController();
  const mounts = new Map<string, string>();
  const work = new Map<string, ReturnType<typeof Promise.withResolvers<AsyncJobRunResult>>>();
  const releaseReceipt = Promise.withResolvers<void>();
  const manager = new AsyncJobManager({ maxRunningJobs: 12, onJobComplete: () => {} });
  const registry = AgentRegistry.global();
  const recipients: string[] = [];
  const messages: { agent: string; body: string }[] = [];
  const ctl = <T>(...args: string[]): T => JSON.parse(execFileSync(python,
    ['-B', join(root, 'fixture.py'), ...args], { cwd: root, encoding: 'utf8' }));
  const config = join(root, 'ops/native-proof-policy.json');
  const policy = async (guidance: string, order: string, retained_notes: number, version = 1, oss_slots?: 0 | 2) => {
    await writeFile(config + '.new', JSON.stringify({ version, guidance, order, retained_notes, oss_slots }));
    await rename(config + '.new', config);
  };
  const dispatched = (n: number) => reports.some(e => e.state === 'dispatched' && e.gap === `L-meta-${n}`);
  let attach: Awaited<ReturnType<typeof attachNativeDispatch>> | undefined;
  try {
    await mkdir(join(root, '.workdir/frontier'), { recursive: true, mode: 0o700 });
    await mkdir(join(root, 'ops'));
    await mkdir(join(root, '.workdir/runs'), { recursive: true, mode: 0o700 });
    await Promise.all([
      writeFile(sessionFile, ''), writeFile(join(root, 'fixture.py'), fixture),
      writeFile(join(root, 'proof_hints.py'), "from pathlib import Path\nprint(Path('hints.json').read_text())\n"),
      ...['dispatch_sweep', 'native_dispatch'].map(name => writeFile(join(root, name + '.py'),
        `${prefix}\nfrom ${name} import main\nraise SystemExit(main(work=work,clock=lambda:now))\n`)),
    ]);
    await policy('Strategy A', 'ledger', 0);
    const first = ctl<string>('grant', '1', '1000');
    const fake = {
      sessionFile, asyncJobManager: manager, settings: Settings.isolated(),
      getAgentId: () => MAIN_AGENT_ID, sessionManager: { getSessionId: () => SESSION },
      registerSessionChangeCallback: () => () => {}, getPlanModeState: () => undefined,
      hasBuiltInTool: () => true,
      getToolForEvalBridge: (tool: string) => ({
        async execute(_key: string, params: { code: string; tasks: { name: string; agent: string; task: string; tools: string[] }[] }) {
          if (tool === 'eval') {
            if (params.code.startsWith('%load ')) return { content: [] };
            const match = /mount_lead\((".*")\)\)$/.exec(params.code);
            if (!match) throw new Error('unexpected scoped mount request');
            const run = JSON.parse(match[1]);
            const scope = ctl<string>('mount', run);
            mounts.set(scope, run);
            return { content: [{ type: 'text', text: 'PNP_NATIVE_LEAD=' + scope }] };
          }
          expect(params.tasks).toHaveLength(1);
          const item = params.tasks[0];
          const id = item.name.split('x')[0].replace('Proof', '');
          const scope = item.tools[0];
          expect(item.agent).toBe('task');
          expect(mounts.get(scope)).toBeDefined();
          expect(item.tools).toEqual([scope]);
          if (invoked.some(x => x.id === id)) throw new Error('duplicate proof invocation');
          const completion = Promise.withResolvers<AsyncJobRunResult>();
          work.set(id, completion);
          const jobId = manager.register('task', item.name, async () => completion.promise,
            { id: 'job-' + id, agentId: item.name, ownerId: MAIN_AGENT_ID });
          invoked.push({ id, text: item.task, scope });
          if (id === '1') await releaseReceipt.promise;
          return { details: { async: { type: 'task', jobId } } };
        },
        async executePinned(key: string, params: { code: string; tasks: { name: string; agent: string; task: string; tools: string[] }[] },
            pin: { rootEvalTool: string }) {
          expect(ossGate.signal.aborted).toBe(false);
          expect(pinObjects.has(pin)).toBe(false);
          pinObjects.add(pin);
          expect(params.tasks[0].tools).toEqual([pin.rootEvalTool]);
          expect(mounts.has(pin.rootEvalTool)).toBe(true);
          pinnedInvocations.push(params.tasks[0].name);
          return this.execute(key, params);
        },
      }),
    } as unknown as AgentSession;
    attach = await attachNativeDispatch(fake, { root, python, runtime: join(repo, '.workdir/native-runtime'),
      sessionFile, loadOssPin: async () => ({ signal: ossGate.signal }) as never,
      report: e => { reports.push(e); if (e.state === 'policy') revisions.push(e.revision); } });
    await until(() => invoked.length === 1);
    const old = manager.getJob('job-1');
    const claim = ctl<string[][]>('claims')[0];
    expect(claim.slice(0, 2)).toEqual(['L-meta-1', 'invoking']);
    expect(invoked[0].text).toContain('Strategy A');
    expect(mounts.get(invoked[0].scope)).toBe(first);

    await policy('Strategy B', 'expiry', 1);
    ctl('grant', '2', '700');
    const third = ctl<string>('grant', '3', '500');
    const previous = third.replace('-100-new', '-99-old');
    await mkdir(previous);
    await writeFile(join(previous, 'work.md'), 'prior evidence');
    await until(() => dispatched(2) && dispatched(3));
    expect(invoked.slice(1).map(r => r.id)).toEqual(['3', '2']);
    expect(invoked[1].text).toContain(join(previous, 'work.md'));
    expect(invoked[2].text).toContain('Strategy B');
    expect(ctl<string[][]>('claims')[0]).toEqual(claim);
    expect(manager.getJob('job-1')).toBe(old);
    expect(old?.status).toBe('running');
    releaseReceipt.resolve();
    await until(() => dispatched(1));

    await policy('Must not apply', 'ledger', 0, 2);
    ctl('grant', '4', '500');
    await until(() => dispatched(4));
    expect(invoked[3].text).toContain('Strategy B');
    expect(invoked[3].text).not.toContain('Must not apply');

    await policy('Strategy A', 'ledger', 0);
    ctl('grant', '5', '500');
    await until(() => dispatched(5));
    expect(invoked[4].text).toContain('Strategy A');
    expect(revisions).toHaveLength(3);
    expect(revisions[0]).toBe(revisions[2]);
    expect(revisions[0]).not.toBe(revisions[1]);
    const claims = ctl<string[][]>('claims');
    for (const id of ['1', '5']) {
      const agent = manager.getJob('job-' + id)!.agentId!;
      recipients.push(agent);
      registry.register({ id: agent, parentId: MAIN_AGENT_ID, displayName: agent, kind: 'sub',
        session: { deliverIrcMessage: async ({ body }: { body: string }) => {
          messages.push({ agent, body });
          return 'injected';
        } } as unknown as AgentSessionHandle });
    }
    const journal = join(root, '.workdir/frontier/frontier.sqlite3');
    const hint = (id: string, note: string, body: string) => ({
      run: mounts.get(invoked.find(item => item.id === id)!.scope), job: 'job-' + id,
      agent: manager.getJob('job-' + id)!.agentId, expiry: Date.now() / 1000 + 60, hints: [{ note, body }],
    });
    const writeHints = async (rows: unknown[], change: string) => {
      await writeFile(join(root, 'hints.json'), JSON.stringify(rows));
      await writeFile(journal, change);
    };
    const firstHint = hint('1', '41', 'Use the checked first premise.');
    await writeHints([firstHint], 'new exact card');
    await until(() => messages.length >= 1);
    await writeHints([firstHint, hint('5', '42', 'Check the distinct transport premise.')], 'next exact card');
    await until(() => messages.length >= 2);
    expect(messages.map(m => m.agent)).toEqual(recipients);
    expect(messages[0].body).toContain('Use the checked first premise.');
    expect(messages[1].body).toContain('Check the distinct transport premise.');
    expect(claims.map(r => r[4])).toEqual([revisions[0], revisions[1], revisions[1], revisions[1], revisions[0]]);
    expect(claims[0].slice(1, 4)).toEqual(['dispatched', claim[2], 'job-1']);
    expect(mounts.get(invoked[0].scope)).toBe(first);
    expect(ctl('finish', first)).toBe(1);
    work.get('1')?.resolve({ text: 'exact closeout' });
    await old?.promise;
    expect(old?.status).toBe('completed');
    expect(old?.resultText).toBe('exact closeout');
    expect(reports.filter(e => e.state === 'dispatched' && e.gap === 'L-meta-1')).toHaveLength(1);

    ctl('settle', '1');
    await policy('Same role', 'ledger', 0, 1, 2);
    ctl('grant', '6', '500');
    await until(() => dispatched(6));
    expect(pinnedInvocations.map(name => name.split('x')[0])).toEqual(['Proof6']);
    const ossJob = manager.getJob('job-6');
    expect(reports.find(e => e.state === 'dispatched' && e.gap === 'L-meta-6')).toMatchObject({ route: 'oss' });
    ctl('settle', '2');
    ctl('grant', '7', '500');
    await until(() => dispatched(7));
    expect(pinnedInvocations.map(name => name.split('x')[0])).toEqual(['Proof6', 'Proof7']);
    ossGate.abort();
    ctl('settle', '3');
    ctl('grant', '8', '500');
    await until(() => dispatched(8));
    expect(pinnedInvocations).toHaveLength(2);
    expect(invoked.filter(item => item.id === '8')).toHaveLength(1);
    expect(manager.getJob('job-6')).toBe(ossJob);
  } finally {
    releaseReceipt.resolve();
    await attach?.stop();
    for (const id of recipients) registry.unregister(id);
    for (const completion of work.values()) completion.resolve({ text: 'done' });
    await rm(root, { recursive: true, force: true });
  }
}, 30000);
