import { describe, expect, test } from 'bun:test';
import { visibleWidth } from '@oh-my-pi/pi-tui';
import { dashboardCounts, renderDashboard, renderDashboardWidget, type DashboardViewState } from './gleam-dashboard-view';
import type { DashboardSnapshot, SlotView } from './gleam-dashboard-types';
import { isDashboardSnapshot, parseDashboardOptIn } from './gleam-dashboard';

const NOW = 1_796_134_000_000;
function slot(index: number, working: boolean | null = true): SlotView {
  return {
    gap: `L-meta-${100 + index}`, generation: `original-${index}`, scopePhase: 'open', available: true,
    working, workerStartedAt: NOW - 190_000, workerResolvedAt: null, lastActivityAt: NOW - 3_000,
    lease: { issuedAt: NOW - 200_000, expiresAt: NOW + 600_000, lastAcknowledgedBeatAt: NOW - 60_000,
      admitted: true, terminal: false, halted: false, closed: false },
    release: { state: 'none', replyStatus: null, at: null },
    publication: { state: 'none', pr: null, checkedCandidates: 0 },
    agents: [{id: index * 10 + 1, parent: null, role: 'lead', phase: working ? 'running' : 'uncertain', lane: 'model', lastActivityAt: NOW - 3_000,
      attempt: { id: index * 100 + 1, lane: 'model', phase: working ? 'running' : 'finished', startedAt: NOW - 70_000,
        endedAt: working ? null : NOW - 3_000, firstTokenMs: null, inputTokens: null, outputTokens: null, cachedInputTokens: null,
        queueMs: null, runMs: null, peakKiB: null }}],
    candidates: [], outcomes: [], issues: [],
  };
}
function snapshot(): DashboardSnapshot {
  return {version:1, observedAt:NOW,
    owner:{available:true,pid:123,armed:true,stopped:false,capacity:5,charged:5,pendingTakes:0,pendingOperations:0},
    stop:{marker:'absent',checkedAt:NOW-2_000,freshness:'fresh',reason:null},
    route:{available:true,active:'future-generation'},
    slots:[slot(1,false),slot(2,false),slot(3,false),slot(4),slot(5)],
    generations:[{name:'original-4',available:true,paused:false,bootSha256:'a'.repeat(64),activeSha256:'b'.repeat(64),abi:15}], issues:[]};
}
function view(s: DashboardSnapshot | null, status: DashboardViewState['status']='live'): DashboardViewState {
  return {snapshot:s,status,detail:''};
}

describe('read-only dashboard state',()=>{
  test('three uncertain holdings and two executing trees are not five workers',()=>{
    expect(dashboardCounts(snapshot())).toMatchObject({working:2,held:5,unknown:0,headroom:0});
  });
  test('unknown take reservations are charged once and do not become proof trees',()=>{
    const s=snapshot(); s.slots.pop(); s.owner.pendingTakes=1;
    expect(dashboardCounts(s)).toMatchObject({working:1,held:4,unknown:0,headroom:0});
  });
  test('specialists do not multiply occupied proof slots',()=>{
    const s=snapshot(); const target=s.slots[4];
    target.agents[0].phase='waiting';
    target.agents.push({...target.agents[0],id:901,parent:51,role:'specialist',phase:'running'},
                       {...target.agents[0],id:902,parent:51,role:'specialist',phase:'running'});
    expect(dashboardCounts(s).working).toBe(2);
    const detail=renderDashboard(view(s),110,5,NOW).join('\n');
    expect(detail).toContain('901'); expect(detail).toContain('902'); expect(detail).toContain(target.generation!);
  });
  test('invalid frames cannot crash the renderer or silently reconnect a different route',()=>{
    const s=snapshot();
    expect(isDashboardSnapshot(s)).toBe(true);
    s.slots[0].agents[0].attempt!.startedAt=Number.POSITIVE_INFINITY;
    expect(isDashboardSnapshot(s)).toBe(false);
    expect(isDashboardSnapshot({version:1,observedAt:NOW})).toBe(false);
    expect(parseDashboardOptIn({enabled:true,mode:'ssh',sshConfig:'/absolute/config'})).not.toBeNull();
    expect(parseDashboardOptIn({enabled:true,mode:'ssh',refresh:true})).toBeNull();
  });
  test('halted trees are shown separately from a recovered absent upstream STOP',()=>{
    const s=snapshot(); s.owner.armed=false; s.owner.stopped=true;
    for(const row of s.slots){row.working=false;row.lease.halted=true;row.scopePhase='resolved';row.agents[0].phase='cancelled';}
    expect(dashboardCounts(s)).toMatchObject({working:0,held:5,headroom:0});
    const lines=renderDashboard(view(s),150,0,NOW).join('\n');
    expect(lines).toMatch(/marker=absent/); expect(lines).toMatch(/latch=SET/); expect(lines).toMatch(/fresh/);
  });
  test('missing original generation data remains uncertain without inventing empty slots',()=>{
    const s=snapshot(); s.slots[4].available=false; s.slots[4].working=null;
    expect(dashboardCounts(s)).toMatchObject({working:1,unknown:1,headroom:0});
    s.owner.available=false;
    expect(dashboardCounts(s)).toMatchObject({working:null,held:null,unknown:null,headroom:null});
    expect(renderDashboardWidget(view(s),140,NOW).join('\n')).not.toContain('Executing 0');
  });
  test('each original route survives a different future intake pointer',()=>{
    const s=snapshot();
    for(let i=0;i<s.slots.length;i++){
      const detail=renderDashboard(view(s),110,i+1,NOW).join('\n');
      expect(detail).toContain(s.slots[i].gap); expect(detail).toContain(s.slots[i].generation!);
      expect(detail).not.toContain('future-generation');
    }
  });
  test('lease, publication and unconfirmed release remain independently inspectable',()=>{
    const s=snapshot(); const row=s.slots[0]; row.release={state:'sent-unconfirmed',replyStatus:null,at:NOW-500};
    row.publication={state:'checking',pr:null,checkedCandidates:0};
    const output=renderDashboard(view(s),140,1,NOW).join('\n');
    expect(output).toContain('sent-unconfirmed'); expect(output).toContain('checking');
    expect(output).toContain(new Date(row.lease.expiresAt!).toISOString());
    expect(output).toContain(new Date(row.lease.lastAcknowledgedBeatAt!).toISOString());
    expect(dashboardCounts(s).held).toBe(5);
  });
  test('an admitted scope without a first attempt is not represented as provider success',()=>{
    const s=snapshot(); s.slots[0].agents[0].attempt=null;
    const detail=renderDashboard(view(s),120,1,NOW).join('\n');
    expect(detail).toMatch(/Latest attempt: unknown/);
    expect(detail).not.toMatch(/input=0|output=0|first token 0ms/);
  });
  test('stale and disconnected displays retain the old facts but mark them',()=>{
    const s=snapshot();
    expect(renderDashboardWidget(view(s),160,NOW+16_000).join('\n')).toContain('STALE');
    expect(renderDashboardWidget(view(s,'unavailable'),160,NOW+16_000).join('\n')).toContain('UNAVAILABLE');
    const absent=renderDashboardWidget(view(null,'unavailable'),100,NOW).join('\n');
    expect(absent).not.toMatch(/held 0|Executing 0|healthy/);
  });
  test('each slot header shows total tree lifetime, not lease age or the latest attempt',()=>{
    const s=snapshot(); const row=s.slots[0];
    row.workerStartedAt=NOW-3_723_000;
    for(const page of [0,1]){
      const lines=renderDashboard(view(s),180,page,NOW);
      expect(lines.find(line=>line.includes(`${row.gap} |`))).toContain('runtime 1h2m');
      expect(renderDashboard(view(s),180,page,NOW+60_000).join('\n')).toContain('runtime 1h3m');
    }
    row.scopePhase='resolved';row.workerResolvedAt=NOW-3_600_000;
    expect(renderDashboard(view(s),180,0,NOW+60_000).join('\n')).toContain(`${row.gap} | runtime 2m3s`);
    row.workerResolvedAt=null;
    expect(renderDashboard(view(s),180,0,NOW).join('\n')).toContain(`${row.gap} | runtime ?`);
    row.scopePhase='open';row.workerStartedAt=NOW+1_000;
    expect(renderDashboard(view(s),180,0,NOW).join('\n')).toContain(`${row.gap} | runtime clock ahead`);
    row.workerStartedAt=null;
    expect(renderDashboard(view(s),80,0,NOW).join('\n')).toContain(`${row.gap} | runtime ?`);
    row.workerStartedAt=Number.POSITIVE_INFINITY;
    expect(isDashboardSnapshot(s)).toBe(false);
  });
  test('the default view explains waiting and executing without inventing worker failures',()=>{
    const s=snapshot();
    const row=s.slots[0];
    row.agents[0].phase='waiting';
    row.agents[0].attempt!.lane='control';
    row.agents[0].attempt!.phase='finished';
    row.agents[0].attempt!.endedAt=NOW-1_000;
    const out=renderDashboard(view(s),160,0,NOW).join('\n');
    expect(out).toContain('LEAD WAITING');
    expect(out).toContain(`Lead #${row.agents[0].id} waiting`);
    expect(out).toContain('control/finished');
    expect(out).toContain('EXECUTING model');
    expect(out).not.toContain('NOT WORKING');
    expect(out).not.toContain('reply=?');
    expect(out).not.toContain('PR=?');
  });
  test('ready persisted verification lane is separate from the latest completed control attempt',()=>{
    const s=snapshot(); const row=s.slots[0]; const lead=row.agents[0];
    lead.phase='ready'; lead.lane='verify'; lead.attempt!.lane='control';
    for(const page of [0,1]){
      const out=renderDashboard(view(s),240,page,NOW).join('\n');
      expect(out).toContain('LEAD READY');
      expect(out).toContain('pending lane=verify');
      expect(out).toContain(page===0 ? 'control/finished' : 'lane=control state=finished');
      expect(out).toContain('Agents live/nonterminal=1 running=0 uncertain=0 other=0 total=1');
      expect(out).not.toContain('EXECUTING verify');
    }
    lead.lane=null;
    expect(renderDashboard(view(s),240,0,NOW).join('\n')).toContain('pending lane=?');
    lead.phase='waiting'; lead.lane='model';
    expect(renderDashboard(view(s),240,0,NOW).join('\n')).toContain('pending lane=not ready');
  });
  test('terminal children count only in totals and uncertain agents are not running',()=>{
    for(const phase of ['done','failed','cancelled']){
      const s=snapshot(); const row=s.slots[0]; const lead=row.agents[0];
      lead.phase='waiting';
      row.agents.push({...lead,id:900,parent:lead.id,role:'specialist',phase});
      for(const page of [0,1]){
        const out=renderDashboard(view(s),240,page,NOW).join('\n');
        expect(out).toContain('Agents live/nonterminal=1 running=0 uncertain=0 other=0 total=2');
        expect(out).toContain('children live/nonterminal=0 running=0 uncertain=0 other=0 total=1');
      }
      expect(dashboardCounts(s)).toMatchObject({working:2,held:5});
    }
    const s=snapshot();
    expect(renderDashboard(view(s),240,0,NOW).join('\n')).toContain('Agents live/nonterminal=0 running=0 uncertain=1 other=0 total=1');
  });
  test('candidate infrastructure faults remain visible when no candidates are checked',()=>{
    const s=snapshot(); const row=s.slots[0]; const attempt=row.agents[0].attempt!;
    row.candidates=[{attemptId:120918,state:'infrastructure_fault',
      freeze:{...attempt,id:2850,lane:'freeze',phase:'finished',queueMs:13,runMs:15,peakKiB:2048},
      verification:{...attempt,id:2851,lane:'verify',phase:'failed',queueMs:null,runMs:22_223,peakKiB:null},
      diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault',at:NOW-3_000}}];
    row.working=true; row.agents[0].phase='running';
    row.agents[0].attempt={...attempt,id:2852,phase:'running',endedAt:null};
    for(const page of [0,1]){
      const out=renderDashboard(view(s),300,page,NOW).join('\n');
      expect(out).toContain('checked candidates=0');
      expect(out).toContain('Candidate #120918 state=infrastructure_fault');
      expect(out).toContain('freeze #2850 freeze/finished');
      expect(out).toContain('verification #2851 verify/failed');
      expect(out).toContain('EXECUTING model');
      expect(out).toContain('queue=13ms run=15ms peak=2048KiB');
      expect(out).toContain('queue=? run=22223ms peak=?');
      expect(out).toContain('kind=infrastructure_fault source=events.candidate_infrastructure_fault');
      expect(out).toContain(`at=${new Date(NOW-3_000).toISOString()}`);
      expect(out).not.toContain('WAITING PUBLICATION (CHECKED)');
      expect(out).not.toContain('healthy');
    }
    const detail=renderDashboard(view(s),300,1,NOW).join('\n');
    expect(detail).toContain('queue=13ms run=15ms peak=2048KiB');
  });
  test('failed freeze outcomes without a frozen candidate survive a later model attempt',()=>{
    const s=snapshot(); const row=s.slots[0]; const lead=row.agents[0];
    const freeze={...lead.attempt!,id:3850,lane:'freeze',phase:'failed',endedAt:NOW-30_000,queueMs:null,runMs:73,peakKiB:null};
    row.outcomes=[{attempt:freeze,outcome:'infrastructure_fault',
      diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault',at:NOW-30_000}}];
    row.working=true; lead.phase='running'; lead.attempt={...lead.attempt!,id:3851,phase:'running',endedAt:null};
    for(const page of [0,1]){
      const out=renderDashboard(view(s),300,page,NOW).join('\n');
      expect(out).toContain('EXECUTING model');
      expect(out).toContain('checked candidates=0');
      expect(out).toContain(page===0 ? 'Candidates observed=0' : 'Candidates: 0 bounded records observed');
      expect(out).toContain('Attempt outcome #3850 freeze/failed outcome=infrastructure_fault');
      expect(out).toContain('queue=? run=73ms peak=?');
      expect(out).toContain('kind=infrastructure_fault source=events.candidate_infrastructure_fault');
      expect(out).toContain(`at=${new Date(NOW-30_000).toISOString()}`);
      expect(out).not.toContain('Candidate #3850');
      expect(out).not.toContain('healthy');
    }
    expect(isDashboardSnapshot(s)).toBe(true);
  });
  test('an unlinked running verifier is not claimed to lack a candidate or assigned to one',()=>{
    const s=snapshot();const row=s.slots[4];const attempt=row.agents[0].attempt!;
    row.candidates=[{attemptId:410,state:'queued',freeze:{...attempt,id:410,lane:'freeze',phase:'finished'},verification:null,diagnostic:null}];
    row.outcomes=[{attempt:{...attempt,id:411,lane:'verify',phase:'running',endedAt:null},outcome:'running',diagnostic:null}];
    const out=renderDashboard(view(s),300,5,NOW).join('\n');
    expect(out).toContain('Candidate #410 state=queued');
    expect(out).toContain('verification unknown / not recorded');
    expect(out).toContain('Attempt outcome #411 verify/running');
    expect(out).toContain('no candidate association asserted');
    expect(out).not.toMatch(/[Nn]on-candidate/);
  });
  test('rejected and kernel-checked candidates are independent outcomes',()=>{
    const s=snapshot(); const row=s.slots[0]; const attempt=row.agents[0].attempt!;
    row.agents[0].phase='waiting'; row.publication.checkedCandidates=1;
    row.candidates=[
      {attemptId:1207722294,state:'kernel_checked',freeze:{...attempt,lane:'freeze'},verification:{...attempt,id:2220,lane:'verify'},diagnostic:null},
      {attemptId:1207722295,state:'rejected',freeze:{...attempt,lane:'freeze'},verification:{...attempt,id:2221,lane:'verify',phase:'failed'},
        diagnostic:{kind:'rejected',source:'events.candidate_rejected',at:NOW-1_000}},
    ];
    for(const page of [0,1]){
      const out=renderDashboard(view(s),300,page,NOW).join('\n');
      expect(out).toContain('WAITING PUBLICATION (CHECKED)');
      expect(out).toContain('checked candidates=1');
      if(page===0) expect(out).toContain('Candidates observed=2: kernel_checked=1 rejected=1');
      else expect(out).toContain('Candidate #1207722294 state=kernel_checked');
      expect(out).toContain('Candidate #1207722295 state=rejected');
      expect(out).toContain('verification #2221 verify/failed');
      expect(out).toContain('kind=rejected source=events.candidate_rejected');
      expect(out).toContain('preflight cause not recorded');
      expect(out).not.toContain('healthy');
    }
  });
  test('default summarizes bounded candidates while detail retains every record',()=>{
    const s=snapshot(); const row=s.slots[0]; const attempt=row.agents[0].attempt!;
    row.candidates=Array.from({length:10},(_,index)=>({attemptId:700+index,state:index===9 ? 'rejected' : 'kernel_checked',
      freeze:{...attempt,lane:'freeze'},verification:{...attempt,id:800+index,lane:'verify',phase:index===9 ? 'failed' : 'finished'},
      diagnostic:index===9 ? {kind:'rejected',source:'events.candidate_rejected',at:NOW-1_000} : null}));
    row.publication.checkedCandidates=9;
    const overview=renderDashboard(view(s),150,0,NOW).join('\n');
    expect(overview).toContain('kernel_checked=9 rejected=1');
    expect(overview).toContain('Candidate #709 state=rejected');
    for(let id=700;id<709;id++) expect(overview).not.toContain(`Candidate #${id}`);
    const detail=renderDashboard(view(s),150,1,NOW).join('\n');
    for(let id=700;id<=709;id++) expect(detail).toContain(`Candidate #${id}`);
  });
  test('malformed candidate and typed outcome records are rejected by the consumer',()=>{
    const s=snapshot(); const row=s.slots[0]; const attempt=row.agents[0].attempt!;
    const candidate={attemptId:12,state:'frozen',freeze:attempt,verification:null,diagnostic:null};
    const outcome={attempt,outcome:'infrastructure_fault',diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault',at:NOW}};
    row.candidates=[candidate]; row.outcomes=[outcome];
    expect(isDashboardSnapshot(s)).toBe(true);
    const { runMs: omitted, ...missingRunMetric }=attempt;
    const { at: omittedAt, ...missingDiagnosticTime }=outcome.diagnostic;
    for(const invalid of [
      {...row,candidates:[{...candidate,freeze:missingRunMetric}]},
      {...row,candidates:[{...candidate,diagnostic:missingDiagnosticTime}]},
      {...row,outcomes:[{...outcome,attempt:null}]},
      {...row,outcomes:[{...outcome,attempt:missingRunMetric}]},
      {...row,outcomes:[{...outcome,diagnostic:missingDiagnosticTime}]},
    ]) expect(isDashboardSnapshot({...s,slots:[invalid]})).toBe(false);
  });
  test('every slot page retains shared STOP and exact owning-generation code facts',()=>{
    const s=snapshot(); s.owner.armed=false; s.owner.stopped=true;
    s.stop={marker:'present',freshness:'stale',checkedAt:NOW-60_000,reason:'operator_stop'};
    s.generations=s.slots.map((row,index)=>({name:row.generation!,available:true,paused:index===0,
      bootSha256:String(index+1).repeat(64),activeSha256:String(index+6).repeat(64),abi:15+index}));
    s.generations.push({name:'future-generation',available:true,paused:false,
      bootSha256:'e'.repeat(64),activeSha256:'f'.repeat(64),abi:99});
    for(let index=0;index<s.slots.length;index++){
      const out=renderDashboard(view(s),300,index+1,NOW).join('\n');
      const generation=s.generations[index];
      expect(out).toContain('STOP marker=present (stale); latch=SET; armed=no');
      expect(out).toContain(`STOP checked ${new Date(NOW-60_000).toISOString()}`);
      expect(out).toContain(`Original owning generation ${generation.name} | available | paused=${index===0 ? 'yes' : 'no'} | ABI ${15+index}`);
      expect(out).toContain(`boot ${generation.bootSha256} | active ${generation.activeSha256}`);
      expect(out).not.toContain('e'.repeat(64));
      expect(out).not.toContain('f'.repeat(64));
      expect(out).not.toContain('ABI 99');
    }
    s.generations=s.generations.filter(generation=>generation.name!==s.slots[0].generation);
    const missing=renderDashboard(view(s),300,1,NOW).join('\n');
    expect(missing).toContain('Original owning generation original-1 | UNAVAILABLE | paused=? | ABI ?');
    expect(missing).toContain('boot ? | active ?');
    expect(missing).not.toContain('e'.repeat(64));
  });
  test('observed attempt metrics are explicit and unknown metrics never become zero',()=>{
    const s=snapshot(); const attempt=s.slots[0].agents[0].attempt!;
    const unknown=renderDashboard(view(s),240,1,NOW).join('\n');
    expect(unknown).toContain('Observed queue=? run=? peak=?');
    attempt.queueMs=0; attempt.runMs=22_223; attempt.peakKiB=4096;
    expect(renderDashboard(view(s),240,1,NOW).join('\n')).toContain('Observed queue=0ms run=22223ms peak=4096KiB');
  });
  test('ready, failed, cancelled, uncertain and halted remain different visible states',()=>{
    for(const phase of ['ready','failed','cancelled','uncertain']){
      const s=snapshot();const row=s.slots[0];row.agents[0].phase=phase;
      const out=renderDashboard(view(s),160,1,NOW).join('\n');
      expect(out).toContain(phase.toUpperCase());
      expect(out).not.toContain('NOT WORKING');
    }
    const s=snapshot();s.slots[0].lease.halted=true;
    expect(renderDashboard(view(s),160,1,NOW).join('\n')).toContain('HALTED');
  });
  test('a missing direct renewal ACK is not displayed as a renewal failure',()=>{
    const s=snapshot();s.slots[4].lease.lastAcknowledgedBeatAt=null;
    const out=renderDashboard(view(s),160,5,NOW).join('\n');
    expect(out).toContain('ACK not observed');
    expect(out).not.toContain('renewal failed');
    expect(out).toContain(new Date(s.slots[4].lease.expiresAt!).toISOString());
  });
  test('checked proofs awaiting the owner remain visible even without a publication row',()=>{
    const s=snapshot();const row=s.slots[0];
    row.agents[0].phase='waiting';row.publication.checkedCandidates=1;
    for(const page of [0,1]){
      const out=renderDashboard(view(s),160,page,NOW).join('\n');
      expect(out).toContain('WAITING PUBLICATION (CHECKED)');
      expect(out).toContain('checked candidates=1');
      expect(out).toContain('preflight cause not recorded');
      expect(out).not.toContain('NOT WORKING');
      expect(out).not.toContain('FAILED');
    }
  });
  test('boot and active code digests are not conflated',()=>{
    const s=snapshot();const out=renderDashboard(view(s),100,0,NOW).join('\n');
    expect(out).toContain('a'.repeat(64)); expect(out).toContain('b'.repeat(64));
  });
  test('all detailed rows fit narrow terminals and untrusted strings cannot issue terminal controls',()=>{
    const s=snapshot();s.slots[0].issues.push('\u001b]52;c;untrusted\u0007');
    const row=s.slots[0]; const attempt=row.agents[0].attempt!;
    row.candidates=[{attemptId:12,state:'rejected',freeze:attempt,verification:null,
      diagnostic:{kind:'rejected\u001b[31m',source:'events.candidate_rejected\u001b[0m',at:NOW}}];
    row.outcomes=[{attempt:{...attempt,lane:'freeze'},outcome:'infrastructure_fault\u001b[31m',
      diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault',at:NOW}}];
    for(const width of [24,80,140]){
      for(const page of [0,1,2,3,4,5]){
        const rows=renderDashboard(view(s),width,page,NOW);
        expect(rows.every(row=>visibleWidth(row)<=width)).toBe(true);
        expect(rows.join('\n')).not.toContain('\u001b');
      }
      expect(renderDashboardWidget(view(s),width,NOW).length).toBeLessThanOrEqual(5);
    }
  });
});
