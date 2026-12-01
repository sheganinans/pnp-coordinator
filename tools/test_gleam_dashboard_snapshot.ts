import { afterEach, describe, expect, test } from 'bun:test';
import { Database } from 'bun:sqlite';
import { createHash } from 'node:crypto';
import { mkdtempSync, mkdirSync, writeFileSync, utimesSync, readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { collect, readJournal } from './gleam-dashboard-snapshot.js';

const NOW=1_796_134_000_000;
const roots:string[]=[];
afterEach(()=>{for(const root of roots.splice(0))rmSync(root,{recursive:true,force:true});});
const hash=(s:string)=>createHash('sha256').update(s).digest('hex');
function fixture(){
  mkdirSync(join(process.cwd(),'.workdir'),{recursive:true,mode:0o700});
  const root=mkdtempSync(join(process.cwd(),'.workdir/dashboard-test-'));roots.push(root);
  const ownerState=join(root,'owner'),router=join(root,'router'),stop=join(root,'stop');
  for(const p of [ownerState,router,stop])mkdirSync(p,{mode:0o700});
  const registry='a'.repeat(32), identity='b'.repeat(32);
  const raw=JSON.stringify({router,stop_source:stop,private:'sk-fixture-must-never-escape'});
  writeFileSync(join(ownerState,'intake-owner.json'),raw);
  writeFileSync(join(router,'handoff-owner'),registry);
  writeFileSync(join(router,'.ordinary-slot-owner'),JSON.stringify({kind:'native-desk-owner-v1',state:ownerState,registry,config_sha256:hash(raw)}));
  writeFileSync(join(stop,'checked-at'),'');utimesSync(join(stop,'checked-at'),NOW/1000,NOW/1000);
  const owner=new Database(join(ownerState,'intake.sqlite3'));
  owner.exec(`BEGIN;CREATE TABLE intake_control(singleton INTEGER,version INTEGER,armed INTEGER,stopped INTEGER);
    INSERT INTO intake_control VALUES(1,1,1,0);
    CREATE TABLE intake_leases(lease TEXT,gap TEXT,issued_at INTEGER,expires_at INTEGER,admitted INTEGER,terminal INTEGER,halted INTEGER,closed INTEGER,release_reason TEXT);
    CREATE TABLE intake_attempts(id INTEGER PRIMARY KEY,lease TEXT,kind TEXT,sent INTEGER,reply_status INTEGER,received INTEGER,outcome TEXT,recovered INTEGER);
    CREATE TABLE intake_publication(lease TEXT,phase TEXT,pr_number INTEGER);`);
  const routes=new Database(join(router,'handoff.sqlite3'));
  routes.exec(`BEGIN;CREATE TABLE handoff_registry(singleton INTEGER,identity TEXT);
    CREATE TABLE handoff_generations(generation TEXT,state TEXT,identity TEXT);
    CREATE TABLE handoff_current(singleton INTEGER,generation TEXT);
    CREATE TABLE handoff_grants(grant TEXT,generation TEXT,admission_sha256 TEXT);`);
  routes.query('INSERT INTO handoff_registry VALUES(1,?)').run(registry);
  const runtimeByGen=new Map<string,Database>();
  const scopes:string[]=[];
  function generation(name:string){
    const state=join(root,name);mkdirSync(state,{mode:0o700});
    routes.query('INSERT INTO handoff_generations VALUES(?,?,?)').run(name,state,identity);
    writeFileSync(join(state,'managed-generation'),JSON.stringify({version:'managed-v1',generation:name,identity,router,router_identity:registry}));
    const db=new Database(join(state,'runtime.sqlite3'));
    db.exec(`BEGIN;CREATE TABLE scopes(id TEXT,kind TEXT,phase TEXT);
      CREATE TABLE agents(id INTEGER PRIMARY KEY,scope TEXT,parent INTEGER,role TEXT,phase TEXT,lane TEXT NOT NULL DEFAULT 'model',since INTEGER);
      CREATE TABLE attempts(id INTEGER PRIMARY KEY,agent INTEGER,lane TEXT,phase TEXT,started INTEGER,ended INTEGER);
      CREATE TABLE events(seq INTEGER PRIMARY KEY,at INTEGER,scope TEXT,agent INTEGER,attempt INTEGER NOT NULL DEFAULT 0,kind TEXT NOT NULL,detail TEXT NOT NULL,queue_ms INTEGER,run_ms INTEGER,peak_kib INTEGER,input_tokens INTEGER,output_tokens INTEGER);
      CREATE INDEX timeline ON events(scope,seq);
      CREATE INDEX attempt_events ON events(attempt,kind) WHERE attempt>0;
      CREATE TABLE model_metrics(attempt INTEGER PRIMARY KEY,first_token_ms INTEGER,cached_input_tokens INTEGER);
      CREATE TABLE candidates(scope TEXT,digest TEXT,filename TEXT,attempt INTEGER,state TEXT,PRIMARY KEY(scope,digest));
      CREATE INDEX candidate_attempts ON candidates(attempt,scope,digest);
      CREATE TABLE inbox(id INTEGER PRIMARY KEY,recipient INTEGER,sender INTEGER,body TEXT,seen INTEGER);
      CREATE TABLE admission_receipts(grant_id TEXT,fingerprint TEXT,response TEXT);`);
    runtimeByGen.set(name,db);return db;
  }
  const original=generation('original');generation('future');
  routes.exec("INSERT INTO handoff_current VALUES(1,'future')");
  for(let i=0;i<5;i++){
    const lease=`private-lease-${i}`,scope='lease-'+hash(lease);scopes.push(scope);
    owner.query('INSERT INTO intake_leases VALUES(?,?,?,?,1,0,0,0,NULL)').run(lease,`L-meta-${100+i}`,NOW-200_000,NOW+600_000);
    routes.query('INSERT INTO handoff_grants VALUES(?,?,?)').run(scope,'original','c'.repeat(64));
    original.query("INSERT INTO scopes VALUES(?,'grant','open')").run(scope);
    original.query("INSERT INTO agents(id,scope,parent,role,phase,since) VALUES(?,?,0,'lead',?,?)").run(i+1,scope,i<3?'uncertain':'running',NOW-30_000);
    original.query("INSERT INTO attempts VALUES(?,?,'model',?,?,?)").run(i+1,i+1,i<3?'finished':'running',NOW-70_000,i<3?NOW-30_000:null);
    original.query("INSERT INTO events(seq,at,scope,agent,attempt,kind,detail) VALUES(?,?,?,?,?,'started','model')").run(i+1,NOW-30_000,scope,i+1,i+1);
    original.query('INSERT INTO admission_receipts VALUES(?,?,?)').run(scope,'c'.repeat(64),JSON.stringify({ok:true,data:i+1}));
  }
  owner.exec('COMMIT');routes.exec('COMMIT');for(const db of runtimeByGen.values())db.exec('COMMIT');
  const status=async()=>({ok:true,data:{boot_sha256:'d'.repeat(64),active_sha256:'e'.repeat(64),abi:15,paused:false}});
  const options={ownerState,ownerPid:123,now:NOW,status};
  const close=()=>{owner.close();routes.close();for(const db of runtimeByGen.values())db.close();};
  return {root,ownerState,router,stop,owner,routes,original,scopes,status,options,close};
}

function event(db:Database,scope:string,agent:number,attempt:number,kind:string,detail:string,metrics:{queue?:number;run?:number;peak?:number}={}){
  db.query('INSERT INTO events(at,scope,agent,attempt,kind,detail,queue_ms,run_ms,peak_kib) VALUES(?,?,?,?,?,?,?,?,?)')
    .run(NOW-1000,scope,agent,attempt,kind,detail,metrics.queue??null,metrics.run??null,metrics.peak??null);
}
interface CandidateFixture { original:Database; scopes:string[] }
function candidate(f:CandidateFixture,freeze:number,verification:number,state:string,agent=5,scope=f.scopes[4]){
  const db=f.original,digest=hash(`candidate-${freeze}`);
  db.query("INSERT INTO attempts VALUES(?,?,'freeze','finished',?,?)").run(freeze,agent,NOW-40_000,NOW-39_000);
  event(db,scope,agent,freeze,'started','freeze',{queue:31});
  event(db,scope,agent,0,'candidate_frozen',digest);
  event(db,scope,agent,freeze,'finished','candidate frozen',{run:15});
  db.query('INSERT INTO candidates VALUES(?,?,?,?,?)').run(scope,digest,'private-candidate-filename',freeze,state);
  if(verification){
    db.query("INSERT INTO attempts VALUES(?,?,'verify','finished',?,?)").run(verification,agent,NOW-30_000,NOW-7000);
    event(db,scope,agent,verification,'started','verify',{queue:7});
    event(db,scope,agent,0,`candidate_${state}`,digest);
    event(db,scope,agent,0,'message','from 0');
    event(db,scope,agent,verification,'finished',state,{run:state==='infrastructure_fault'?22_223:81,peak:2048});
  }
  return digest;
}

describe('bound original-generation observer',()=>{
  test('separates five charged leases from two active trees and the future generation',async()=>{
    const f=fixture();try{
      const s=await collect(f.options);
      expect(s.owner.charged).toBe(5);expect(s.slots.filter(x=>x.working).length).toBe(2);
      expect(s.slots.map(x=>x.generation)).toEqual(Array(5).fill('original'));
      expect(s.route.active).toBe('future');
      expect(s.generations.find(x=>x.name==='original')).toMatchObject({bootSha256:'d'.repeat(64),activeSha256:'e'.repeat(64),abi:15});
      expect(JSON.stringify(s)).not.toMatch(/private-lease-|sk-fixture|lease-[a-f0-9]{64}|intake-owner\.json/);
    }finally{f.close();}
  });
  test('worker lifetime uses the receipt-bound lead creation and stops at grant resolution',async()=>{
    const f=fixture();try{
      const db=f.original,scope=f.scopes[4],started=NOW-3_723_000;
      db.query("INSERT INTO events(at,scope,agent,kind,detail) VALUES(?,?,5,'agent_created','lead')").run(started,scope);
      db.query("INSERT INTO events(at,scope,agent,kind,detail) VALUES(?,?,99,'agent_created','specialist')").run(NOW-20_000,scope);
      let s=await collect(f.options);
      expect(s.slots[4]).toMatchObject({workerStartedAt:started,workerResolvedAt:null});
      expect(s.slots[3].workerStartedAt).toBeNull();
      db.exec("UPDATE agents SET since=1796133999999 WHERE id=5;UPDATE scopes SET phase='resolved'");
      db.query("INSERT INTO events(at,scope,agent,kind,detail) VALUES(?,?,0,'grant_resolved','released')").run(NOW-3_600_000,scope);
      s=await collect({...f.options,now:NOW+60_000});
      expect(s.slots[4]).toMatchObject({workerStartedAt:started,workerResolvedAt:NOW-3_600_000});
      db.query("UPDATE admission_receipts SET response=? WHERE grant_id=?").run('{"ok":true,"data":99}',scope);
      s=await collect(f.options);
      expect(s.slots[4].workerStartedAt).toBeNull();
    }finally{f.close();}
  });
  test('STOP latch remains distinct after trusted absent marker freshness recovers',async()=>{
    const f=fixture();try{
      f.owner.exec('UPDATE intake_control SET armed=0,stopped=1; UPDATE intake_leases SET halted=1');
      f.original.exec("UPDATE scopes SET phase='resolved';UPDATE agents SET phase='cancelled'");
      const s=await collect(f.options);
      expect(s.owner).toMatchObject({charged:5,armed:false,stopped:true});
      expect(s.stop).toMatchObject({marker:'absent',freshness:'fresh'});
      expect(s.slots.every(x=>x.working===false)).toBe(true);
    }finally{f.close();}
  });
  test('an admission with no model attempt is not active execution',async()=>{
    const f=fixture();try{
      f.original.exec("DELETE FROM attempts WHERE agent=5;UPDATE agents SET phase='ready' WHERE id=5");
      const s=await collect(f.options);expect(s.slots[4].working).toBe(false);expect(s.slots[4].agents[0].attempt).toBeNull();
    }finally{f.close();}
  });
  test('waiting lead with two executing specialists still counts one proof tree',async()=>{
    const f=fixture();try{
      f.original.exec("UPDATE agents SET phase='waiting' WHERE id=5;UPDATE attempts SET phase='finished',ended=1796133999000 WHERE agent=5");
      for(const id of [61,62]){
        f.original.query("INSERT INTO agents(id,scope,parent,role,phase,lane,since) VALUES(?,?,5,'specialist','running','cheap',?)").run(id,f.scopes[4],NOW-1000);
        f.original.query("INSERT INTO attempts VALUES(?,?,'cheap','running',?,NULL)").run(id,id,NOW-1000);
      }
      const s=await collect(f.options);expect(s.slots[4].working).toBe(true);expect(s.slots[4].agents.length).toBe(3);
      expect(s.slots.filter(x=>x.working).length).toBe(2);
    }finally{f.close();}
  });
  test('queued and sent-unconfirmed releases keep their charged slots',async()=>{
    const f=fixture();try{
      f.owner.exec("UPDATE intake_leases SET release_reason='unresolved' WHERE gap='L-meta-104'");
      let s=await collect(f.options);expect(s.slots[4].release.state).toBe('queued');expect(s.owner.charged).toBe(5);
      f.owner.query("INSERT INTO intake_attempts VALUES(100,'private-lease-4','release',?,NULL,NULL,NULL,0)").run(NOW-300);
      s=await collect(f.options);expect(s.slots[4].release.state).toBe('sent/unknown');expect(s.owner.charged).toBe(5);
      expect(s.slots[4].working).toBe(false);
    }finally{f.close();}
  });
  test('recovered beat readback is not an acknowledged renewal',async()=>{
    const f=fixture();try{
      f.owner.query("INSERT INTO intake_attempts VALUES(100,'private-lease-4','beat',?,200,?,?,0)").run(NOW-60_500,NOW-60_000,JSON.stringify(['renewed',NOW+600_000]));
      f.owner.query("INSERT INTO intake_attempts VALUES(101,'private-lease-4','beat',?,200,?,?,1)").run(NOW-1500,NOW-1000,JSON.stringify(['renewed',NOW+600_000]));
      const s=await collect(f.options);expect(s.slots[4].lease.lastAcknowledgedBeatAt).toBe(NOW-60_000);
    }finally{f.close();}
  });
  test('pending takes consume capacity without appearing as another worker',async()=>{
    const f=fixture();try{
      f.owner.exec("UPDATE intake_leases SET closed=1 WHERE gap='L-meta-104';INSERT INTO intake_attempts VALUES(100,NULL,'take',1796133999000,NULL,NULL,NULL,0)");
      const s=await collect(f.options);expect(s.owner).toMatchObject({charged:5,pendingTakes:1});expect(s.slots.length).toBe(4);
    }finally{f.close();}
  });
  test('missing or paused runtime status leaves execution uncertain rather than healthy',async()=>{
    const f=fixture();try{
      let s=await collect({...f.options,status:null});expect(s.slots[4].working).toBeNull();
      s=await collect({...f.options,status:async()=>({ok:true,data:{...(await f.status()).data,paused:true}})});
      expect(s.slots[4].working).toBeNull();expect(s.slots[4].agents[0].phase).toBe('running');
    }finally{f.close();}
  });
  test('binding changes during a fleet sample discard all authority claims',async()=>{
    const f=fixture();try{
      const s=await collect({...f.options,status:async()=>{
        writeFileSync(join(f.router,'.ordinary-slot-owner'),'changed');return f.status();
      }});
      expect(s.owner.available).toBe(false);expect(s.slots).toEqual([]);
    }finally{f.close();}
  });
  test('query-only access cannot change a live journal',()=>{
    const f=fixture();try{
      const path=join(f.ownerState,'intake.sqlite3');const before=hash(readFileSync(path).toString('base64'));const issues:string[]=[];
      expect(readJournal(path,'fixture',issues,j=>j.all('DELETE FROM intake_leases'))).toBeNull();
      expect(f.owner.query('SELECT count(*) n FROM intake_leases').get()).toEqual({n:5});
      expect(hash(readFileSync(path).toString('base64'))).toBe(before);
    }finally{f.close();}
  });
  test('ready pending lane is persisted, not the completed latest attempt lane',async()=>{
    const f=fixture();try{
      f.original.exec("UPDATE agents SET phase='ready',lane='freeze' WHERE id=5;UPDATE attempts SET phase='finished',ended=1796133999000 WHERE id=5");
      const s=await collect(f.options);
      expect(s.slots[4].agents[0]).toMatchObject({phase:'ready',lane:'freeze',attempt:{lane:'model',phase:'finished'}});
      expect(s.slots[4].working).toBe(false);
    }finally{f.close();}
  });
  test('two candidate digests retain their own freeze and verification outcomes',async()=>{
    const f=fixture();try{
      candidate(f,100,101,'kernel_checked');candidate(f,200,201,'rejected');
      f.original.exec("UPDATE events SET run_ms=21 WHERE attempt=200 AND kind='finished'");
      f.original.query("INSERT INTO attempts VALUES(999,5,'verify','finished',?,?)").run(NOW-300,NOW-100);
      event(f.original,f.scopes[4],5,999,'finished','kernel_checked',{run:999});
      const s=await collect(f.options),rows=s.slots[4].candidates;
      expect(s.slots[4].publication.checkedCandidates).toBe(1);
      expect(rows.map(x=>[x.attemptId,x.state,x.freeze?.id,x.verification?.id])).toEqual([
        [200,'rejected',200,201],[100,'kernel_checked',100,101]]);
      expect(rows[0].freeze).toMatchObject({queueMs:31,runMs:21,peakKiB:null});
      expect(rows[0].verification).toMatchObject({queueMs:7,runMs:81,peakKiB:2048});
      expect(rows[0].diagnostic).toEqual({kind:'rejected',source:'events.candidate_rejected',at:NOW-1000});
      expect(s.slots[4].outcomes.find(x=>x.attempt.id===999)?.outcome).toBe('kernel_checked');
    }finally{f.close();}
  });
  test('infrastructure fault remains visible with zero checked candidates and later model progress',async()=>{
    const f=fixture();try{
      candidate(f,2850,2851,'infrastructure_fault');
      f.original.query("INSERT INTO attempts VALUES(3000,5,'model','running',?,NULL)").run(NOW-20);
      const slot=(await collect(f.options)).slots[4];
      expect(slot.publication.checkedCandidates).toBe(0);
      expect(slot.agents[0].attempt?.id).toBe(3000);
      expect(slot.candidates[0]).toMatchObject({attemptId:2850,state:'infrastructure_fault',
        verification:{id:2851,runMs:22_223},diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault'}});
      expect(slot.issues.join(' ')).toContain('fault cause unknown');
    }finally{f.close();}
  });
  test('missing exact sequence or wrong agent/scope never borrows a latest verification',async()=>{
    const f=fixture();try{
      const digest=candidate(f,100,0,'queued');
      f.original.query("INSERT INTO attempts VALUES(200,5,'verify','finished',?,?)").run(NOW-200,NOW-100);
      event(f.original,f.scopes[4],5,0,'candidate_kernel_checked',digest);
      event(f.original,f.scopes[4],5,0,'message','from 0');
      event(f.original,f.scopes[4],5,0,'unrelated','secret-unrelated-event');
      event(f.original,f.scopes[4],5,200,'finished','kernel_checked');
      f.original.query("INSERT INTO agents(id,scope,parent,role,phase,since) VALUES(60,?,5,'specialist','done',?)").run(f.scopes[4],NOW);
      f.original.query("INSERT INTO attempts VALUES(201,60,'verify','finished',?,?)").run(NOW-200,NOW-100);
      event(f.original,f.scopes[4],60,0,'candidate_kernel_checked',digest);
      event(f.original,f.scopes[4],60,0,'message','from 0');
      event(f.original,f.scopes[4],60,201,'finished','kernel_checked');
      f.original.query("INSERT INTO attempts VALUES(202,4,'verify','finished',?,?)").run(NOW-200,NOW-100);
      event(f.original,f.scopes[3],4,0,'candidate_kernel_checked',digest);
      event(f.original,f.scopes[3],4,0,'message','from 0');
      event(f.original,f.scopes[3],4,202,'finished','kernel_checked');
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates[0].verification).toBeNull();expect(slot.candidates[0].diagnostic).toBeNull();
      expect(slot.issues.join(' ')).toContain('verification relation not observed');
    }finally{f.close();}
  });
  test('uncorrelated cancelled and uncertain states remain explicit, not checked',async()=>{
    const f=fixture();try{
      for(const [id,state] of [[100,'queued'],[200,'cancelled'],[300,'uncertain']] as const)candidate(f,id,0,state);
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates.map(x=>x.state)).toEqual(['uncertain','cancelled','queued']);
      expect(slot.candidates.every(x=>x.verification===null)).toBe(true);
      expect(slot.publication.checkedCandidates).toBe(0);
    }finally{f.close();}
  });
  test('unbound freeze result stays separate and never invents a candidate',async()=>{
    const f=fixture();try{
      f.original.query("INSERT INTO attempts VALUES(100,5,'freeze','finished',?,?)").run(NOW-3000,NOW-1000);
      event(f.original,f.scopes[4],5,100,'finished','tool reply',{run:22_223});
      f.original.query("INSERT INTO attempts VALUES(101,5,'model','running',?,NULL)").run(NOW-500);
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates).toEqual([]);
      expect(slot.outcomes).toMatchObject([{attempt:{id:100,lane:'freeze',runMs:22_223},outcome:'unknown',diagnostic:null}]);
      expect(slot.issues.join(' ')).toContain('typed freeze/verify result not recorded');
    }finally{f.close();}
  });
  test('missing optional metric columns and agent lane remain unknown without losing runtime',async()=>{
    const f=fixture();try{
      candidate(f,100,101,'kernel_checked');
      f.original.exec('ALTER TABLE events DROP COLUMN queue_ms;ALTER TABLE events DROP COLUMN run_ms;ALTER TABLE events DROP COLUMN peak_kib;ALTER TABLE agents DROP COLUMN lane;DROP TABLE model_metrics');
      const s=await collect(f.options),slot=s.slots[4];
      expect(slot.available).toBe(true);expect(slot.agents[0].lane).toBeNull();
      expect(slot.candidates[0].verification).toMatchObject({id:101,queueMs:null,runMs:null,peakKiB:null,firstTokenMs:null,cachedInputTokens:null});
      expect(s.issues.join(' ')).toContain('missing column "events.run_ms"');
    }finally{f.close();}
  });
  test('missing candidate schema does not become a healthy empty count',async()=>{
    const f=fixture();try{
      f.original.exec('DROP TABLE candidates');
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates).toEqual([]);expect(slot.publication.checkedCandidates).toBeNull();
      expect(slot.issues.join(' ')).toContain('empty page does not establish no candidates');
    }finally{f.close();}
  });
  test('candidate and attempt pages are bounded and announce truncation',async()=>{
    const f=fixture();try{
      for(let id=100;id<109;id++)candidate(f,id,0,'queued');
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates.length).toBe(8);expect(slot.outcomes.length).toBeLessThanOrEqual(8);
      expect(slot.issues.join(' ')).toContain('candidate page truncated');
    }finally{f.close();}
  });
  test('marker rechecks explicitly do not claim SQLite opened-inode stability',async()=>{
    const f=fixture();try{
      expect((await collect(f.options)).issues.join(' ')).toContain('opened-file inode stability not established');
    }finally{f.close();}
  });
  test('typed unbound verify fault is a real attempt outcome, not a fabricated candidate',async()=>{
    const f=fixture();try{
      f.original.query("INSERT INTO attempts VALUES(100,5,'verify','finished',?,?)").run(NOW-30_000,NOW-7000);
      event(f.original,f.scopes[4],5,100,'finished','infrastructure_fault',{run:22_223});
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates).toEqual([]);
      expect(slot.outcomes).toMatchObject([{attempt:{id:100,lane:'verify',runMs:22_223},outcome:'infrastructure_fault',
        diagnostic:{kind:'infrastructure_fault',source:'events.finished',at:NOW-1000}}]);
    }finally{f.close();}
  });
  test('multiple exact verdict relations are ambiguous rather than selecting a convenient latest',async()=>{
    const f=fixture();try{
      const digest=candidate(f,100,101,'kernel_checked');
      f.original.query("INSERT INTO attempts VALUES(102,5,'verify','finished',?,?)").run(NOW-300,NOW-100);
      event(f.original,f.scopes[4],5,0,'candidate_kernel_checked',digest);
      event(f.original,f.scopes[4],5,0,'message','from 0');
      event(f.original,f.scopes[4],5,102,'finished','kernel_checked');
      const row=(await collect(f.options)).slots[4].candidates[0];
      expect(row.verification).toBeNull();expect(row.diagnostic).toBeNull();
    }finally{f.close();}
  });
  test('absent producer events do not synthesize observed metrics from wall time',async()=>{
    const f=fixture();try{
      candidate(f,100,0,'queued');
      f.original.exec('DELETE FROM events WHERE attempt=100');
      const freeze=(await collect(f.options)).slots[4].candidates[0].freeze;
      expect(freeze).toMatchObject({id:100,startedAt:NOW-40_000,endedAt:NOW-39_000,queueMs:null,runMs:null,peakKiB:null});
    }finally{f.close();}
  });
  test('retained exact verification survives more than 1024 newer unrelated scope events',async()=>{
    const f=fixture();try{
      candidate(f,100,101,'infrastructure_fault');
      f.original.exec('BEGIN');
      f.original.query(`WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<1024)
        INSERT INTO events(at,scope,agent,attempt,kind,detail) SELECT ?,?,5,0,'message','unprojected' FROM n`).run(NOW,f.scopes[4]);
      f.original.exec('COMMIT');
      const slot=(await collect(f.options)).slots[4];
      expect(slot.candidates[0]).toMatchObject({state:'infrastructure_fault',verification:{id:101,runMs:22_223},
        diagnostic:{kind:'infrastructure_fault',source:'events.candidate_infrastructure_fault'}});
    }finally{f.close();}
  });
  test('serialized collector stdout contains no raw private event or tool details',async()=>{
    const f=fixture();try{
      candidate(f,100,101,'infrastructure_fault');
      const sentinel='SECRET_STDERR_THREAD_CREATION_SENTINEL';
      event(f.original,f.scopes[4],5,0,'agent_failed',sentinel);
      f.original.query('INSERT INTO inbox VALUES(1453,5,0,?,0)').run(sentinel);
      f.original.query("INSERT INTO attempts VALUES(999,5,'freeze','finished',?,?)").run(NOW-200,NOW-100);
      event(f.original,f.scopes[4],5,999,'finished',sentinel);
      const collector=join(process.cwd(),'tools/gleam-dashboard-snapshot.js');
      const child=Bun.spawn([process.execPath,'--eval',`import { collect } from ${JSON.stringify(collector)};process.stdout.write(JSON.stringify(await collect(${JSON.stringify({ownerState:f.ownerState,ownerPid:123,now:NOW})})));`],
        {env:{...process.env,BUN_BE_BUN:'1'},stdout:'pipe',stderr:'pipe'});
      const stdout=await new Response(child.stdout).text(),stderr=await new Response(child.stderr).text();
      expect(await child.exited).toBe(0);expect(stderr).toBe('');
      expect(JSON.parse(stdout).slots[4].candidates[0].state).toBe('infrastructure_fault');
      expect(stdout).not.toMatch(/SECRET_|private-lease-|private-candidate|sk-fixture|lease-[a-f0-9]{64}/);
    }finally{f.close();}
  });
});
