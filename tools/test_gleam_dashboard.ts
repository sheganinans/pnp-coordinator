import { describe, expect, test } from 'bun:test';
import { visibleWidth } from '@oh-my-pi/pi-tui';
import { dashboardCounts, renderDashboard, renderDashboardWidget, type DashboardViewState } from './gleam-dashboard-view';
import type { DashboardSnapshot, SlotView } from './gleam-dashboard-types';
import { isDashboardSnapshot, parseDashboardOptIn } from './gleam-dashboard';

const NOW = 1_796_134_000_000;
function slot(index: number, working: boolean | null = true): SlotView {
  return {
    gap: `L-meta-${100 + index}`, generation: `original-${index}`, scopePhase: 'open', available: true,
    working, lastActivityAt: NOW - 3_000,
    lease: { issuedAt: NOW - 200_000, expiresAt: NOW + 600_000, lastAcknowledgedBeatAt: NOW - 60_000,
      admitted: true, terminal: false, halted: false, closed: false },
    release: { state: 'none', replyStatus: null, at: null },
    publication: { state: 'none', pr: null, checkedCandidates: 0 },
    agents: [{id: index * 10 + 1, parent: null, role: 'lead', phase: working ? 'running' : 'uncertain', lastActivityAt: NOW - 3_000,
      attempt: { id: index * 100 + 1, lane: 'model', phase: working ? 'running' : 'finished', startedAt: NOW - 70_000,
        endedAt: working ? null : NOW - 3_000, firstTokenMs: null, inputTokens: null, outputTokens: null, cachedInputTokens: null }}],
    issues: [],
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
