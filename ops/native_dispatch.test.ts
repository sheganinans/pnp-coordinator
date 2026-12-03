import { expect, test } from 'bun:test';
import { execFileSync } from 'node:child_process';
import { mkdtemp, mkdir, rm, writeFile, rename } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import type { AgentSession } from '@oh-my-pi/pi-coding-agent';
import type { AsyncJobRunResult } from '@oh-my-pi/pi-coding-agent/async/job-manager';
import { attachNativeDispatch, type NativeDispatchReport } from './native_dispatch';

const repo = fileURLToPath(new URL('../', import.meta.url));
const runtime = process.env.PNP_TEST_NATIVE_RUNTIME ?? join(repo, '.workdir/native-runtime');
const sdk = (name: string) => import(Bun.resolveSync(`@oh-my-pi/pi-coding-agent${name}`, runtime));
const [{ MAIN_AGENT_ID }, { AsyncJobManager }, { Settings }] = await Promise.all([
  sdk(''), sdk('/async/job-manager'), sdk('/config/settings'),
]);
const SESSION = '10000000-0000-0000-0000-000000000000';

// Both subprocesses are production CLIs; the wrappers only select a temporary journal and fixed clock.
const prefix = `import sys,json,os\nfrom pathlib import Path\nsys.path.insert(0,${JSON.stringify(repo)})\nos.umask(0o077)\nwork=Path.cwd()/'.workdir'\nnow=1700000000\n`;
const fixture = `${prefix}
from uuid import UUID
from datetime import datetime, timezone
from hashlib import sha256
import desk, lifecycle, lead_tools, native_dispatch
command,*args=sys.argv[1:]
if command=='grant':
    i,ttl=map(int,args[:2])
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
    if args[2:] == ['invoking']:
        with desk._local_writer(work) as db:
            claim=native_dispatch._reserve(db,work,str(run),'a'*40,${JSON.stringify(SESSION)},now,None)
            binding=native_dispatch._claim(db,str(run),claim['attempt'],${JSON.stringify(SESSION)})
            assert native_dispatch._begin(db,work,binding,now,None,'d'*64)['state']=='invoking'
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
elif command=='failed-completion':
    run,action=args
    calls=[]
    lead_tools.tool=lambda fn,**kwargs:calls.append(fn)
    lead_tools.mount_lead(run,work=work)
    lifecycle.time.time=lambda:now
    if action=='submit':
        candidate=Path(run)/'scratch'/'proof.lean'
        source=b'theorem candidate : True := trivial\\n'
        candidate.write_bytes(source)
        lifecycle.submit(work,lifecycle.mount_token(work,run),candidate.name,sha256(source).hexdigest(),now)
        job=next(job for job in lifecycle.jobs(work,now) if job['run']==run)
        assert lifecycle.transition(work,job,'checking',now=now)
        assert lifecycle.transition(work,dict(job,phase='checking'),'repair',now=now,message='fixture rejection')
        result=calls[0](action,filename=candidate.name,sha256='0'*64)
    else:
        result=calls[0](action,reason='submitted',evidence='invalid disposition')
    print(json.dumps(result))
elif command=='pause-and-unbind':
    with desk._local_writer(work) as db:
        db.execute('UPDATE intake SET armed=0')
        db.execute('DELETE FROM lead_job WHERE run=?',(args[0],))
    print('null')
elif command=='claims':
    with desk.writer(work) as db:
        print(json.dumps([list(r) for r in db.execute('SELECT l.gap,n.phase,n.attempt,n.job,n.policy_revision FROM native_dispatch n JOIN lease l ON l.id=n.lease ORDER BY l.gap')]))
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
  const mounts = new Map<string, string>();
  const work = new Map<string, ReturnType<typeof Promise.withResolvers<AsyncJobRunResult>>>();
  const releaseReceipt = Promise.withResolvers<void>();
  const manager = new AsyncJobManager({ maxRunningJobs: 12, onJobComplete: () => {} });
  const ctl = <T>(...args: string[]): T => JSON.parse(execFileSync(python,
    ['-B', join(root, 'fixture.py'), ...args], { cwd: root, encoding: 'utf8' }));
  const config = join(root, 'ops/native-proof-policy.json');
  const policy = async (guidance: string, order: string, retained_notes: number, version = 1) => {
    await writeFile(config + '.new', JSON.stringify({ version, guidance, order, retained_notes }));
    await rename(config + '.new', config);
  };
  const dispatched = (n: number) => reports.some(e => e.state === 'dispatched' && e.gap === `L-meta-${n}`);
  let attach: Awaited<ReturnType<typeof attachNativeDispatch>> | undefined;
  try {
    await mkdir(join(root, 'ops'));
    await mkdir(join(root, '.workdir/runs'), { recursive: true, mode: 0o700 });
    await Promise.all([
      writeFile(sessionFile, ''), writeFile(join(root, 'fixture.py'), fixture),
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
          expect(item.tools).toEqual([scope, 'frontier_lookup']);
          if (invoked.some(x => x.id === id)) throw new Error('duplicate proof invocation');
          const completion = Promise.withResolvers<AsyncJobRunResult>();
          work.set(id, completion);
          const jobId = manager.register('task', item.name, async () => completion.promise,
            { id: 'job-' + id, agentId: item.name, ownerId: MAIN_AGENT_ID });
          invoked.push({ id, text: item.task, scope });
          if (id === '1') await releaseReceipt.promise;
          return { details: { async: { type: 'task', jobId } } };
        },
      }),
    } as unknown as AgentSession;
    attach = await attachNativeDispatch(fake, { root, python, runtime,
      sessionFile, report: e => { reports.push(e); if (e.state === 'policy') revisions.push(e.revision); } });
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
    expect(claims.map(r => r[4])).toEqual([revisions[0], revisions[1], revisions[1], revisions[1], revisions[0]]);
    expect(claims[0].slice(1, 4)).toEqual(['dispatched', claim[2], 'job-1']);
    expect(mounts.get(invoked[0].scope)).toBe(first);
    expect(ctl('finish', first)).toBe(1);
    work.get('1')?.resolve({ text: 'exact closeout' });
    await old?.promise;
    expect(old?.status).toBe('completed');
    expect(old?.resultText).toBe('exact closeout');
    expect(reports.filter(e => e.state === 'dispatched' && e.gap === 'L-meta-1')).toHaveLength(1);

    const runFor = (id: string) => mounts.get(invoked.find(item => item.id === id)!.scope)!;
    const fault = (id: string) => reports.find(e => e.state === 'fault' && e.gap === `L-meta-${id}` && e.worker);
    for (const [id, action] of [['2', 'finish'], ['3', 'submit']]) {
      const error = ctl<{ error: string; next: string }>('failed-completion', runFor(id), action);
      expect(typeof error.error).toBe('string');
      expect(error.next).toContain('No decision was acknowledged');
      work.get(id)!.resolve({ text: 'tool returned an error; child ended' });
      await manager.getJob(`job-${id}`)?.promise;
    }
    await until(() => !!fault('2') && !!fault('3'));
    for (const [id, phase] of [['2', 'working'], ['3', 'repair']]) {
      const [, , attempt] = ctl<string[][]>('claims').find(row => row[0] === `L-meta-${id}`)!;
      expect(fault(id)).toMatchObject({ state: 'fault', operation: 'record', run: runFor(id), job: `job-${id}`,
        agent: manager.getJob(`job-${id}`)?.agentId,
        worker: { attempt, session: SESSION, phase, revision: id === '2' ? 0 : 1, reason: 'completed' } });
    }
    expect(fault('1')).toBeUndefined();  // Exact accepted closeout is not an orphan.
    const events = join(root, 'native-dispatch-events.jsonl');
    const state = join(root, 'fault-wait.json');
    const eventLines = ['2', '3'].map(id => JSON.stringify({
      at: new Date().toISOString(), pid: process.pid, event: fault(id),
    }));
    await writeFile(events, eventLines.join('\n') + '\n');
    const waiter = ['-B', join(repo, 'ops/ops-native-fault-wait.py'), '--state', state];
    execFileSync(python, [...waiter, 'init', '--source', events, '--offset', '0'], { timeout: 3000 });
    const page = execFileSync(python, [...waiter, 'wait'], { timeout: 3000, encoding: 'utf8' });
    expect(JSON.parse(page)).toMatchObject({ count: 2 });
    // Main can recover a real submission from the departed job; if it then
    // returns to repair, the new revision still needs its own forced turn.
    ctl('failed-completion', runFor('2'), 'submit');
    await until(() => reports.some(e => e.state === 'fault' && e.job === 'job-2' &&
      e.worker?.phase === 'repair' && e.worker.revision === 1));

    await attach.stop();
    const interrupted = ctl<string>('grant', '6', '1000', 'invoking');
    ctl('pause-and-unbind', runFor('5'));
    const before = ctl<string[][]>('claims');
    reports.length = 0;
    const cold = { ...fake, asyncJobManager: new AsyncJobManager({ onJobComplete: () => {} }) };
    attach = await attachNativeDispatch(cold, { root, python, runtime, sessionFile, report: e => reports.push(e) });
    await until(() => !!fault('4') && !!fault('5') && !!fault('6'));
    expect(fault('4')).toMatchObject({ job: 'job-4', worker: { reason: 'job-missing' } });
    expect(fault('5')).toMatchObject({ run: runFor('5'), job: 'job-5', worker: { reason: 'binding-mismatch' } });
    expect(fault('6')).toMatchObject({ run: interrupted, operation: 'invoke', worker: { reason: 'no-receipt' } });
    expect(fault('6')).not.toHaveProperty('job');
    expect(ctl<string[][]>('claims')).toEqual(before);
    expect(invoked).toHaveLength(5);
  } finally {
    releaseReceipt.resolve();
    await attach?.stop();
    for (const completion of work.values()) completion.resolve({ text: 'done' });
    await rm(root, { recursive: true, force: true });
  }
}, 30000);
