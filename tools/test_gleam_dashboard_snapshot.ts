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
  owner.exec(`CREATE TABLE intake_control(singleton INTEGER,version INTEGER,armed INTEGER,stopped INTEGER);
    INSERT INTO intake_control VALUES(1,1,1,0);
    CREATE TABLE intake_leases(lease TEXT,gap TEXT,issued_at INTEGER,expires_at INTEGER,admitted INTEGER,terminal INTEGER,halted INTEGER,closed INTEGER,release_reason TEXT);
    CREATE TABLE intake_attempts(id INTEGER PRIMARY KEY,lease TEXT,kind TEXT,sent INTEGER,reply_status INTEGER,received INTEGER,outcome TEXT,recovered INTEGER);
    CREATE TABLE intake_publication(lease TEXT,phase TEXT,pr_number INTEGER);`);
  const routes=new Database(join(router,'handoff.sqlite3'));
  routes.exec(`CREATE TABLE handoff_registry(singleton INTEGER,identity TEXT);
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
    db.exec(`CREATE TABLE scopes(id TEXT,kind TEXT,phase TEXT);
      CREATE TABLE agents(id INTEGER,scope TEXT,parent INTEGER,role TEXT,phase TEXT,since INTEGER);
      CREATE TABLE attempts(id INTEGER,agent INTEGER,lane TEXT,phase TEXT,started INTEGER,ended INTEGER);
      CREATE TABLE events(seq INTEGER PRIMARY KEY,at INTEGER,scope TEXT,agent INTEGER,attempt INTEGER,input_tokens INTEGER,output_tokens INTEGER);
      CREATE TABLE model_metrics(attempt INTEGER,first_token_ms INTEGER,cached_input_tokens INTEGER);
      CREATE TABLE candidates(scope TEXT,state TEXT);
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
    original.query("INSERT INTO agents VALUES(?,?,0,'lead',?,?)").run(i+1,scope,i<3?'uncertain':'running',NOW-30_000);
    original.query("INSERT INTO attempts VALUES(?,?,'model',?,?,?)").run(i+1,i+1,i<3?'finished':'running',NOW-70_000,i<3?NOW-30_000:null);
    original.query('INSERT INTO events VALUES(?,?,?,?,?,NULL,NULL)').run(i+1,NOW-30_000,scope,i+1,i+1);
    original.query('INSERT INTO admission_receipts VALUES(?,?,?)').run(scope,'c'.repeat(64),JSON.stringify({ok:true,data:i+1}));
  }
  const status=async()=>({ok:true,data:{boot_sha256:'d'.repeat(64),active_sha256:'e'.repeat(64),abi:15,paused:false}});
  const options={ownerState,ownerPid:123,now:NOW,status};
  const close=()=>{owner.close();routes.close();for(const db of runtimeByGen.values())db.close();};
  return {root,ownerState,router,stop,owner,routes,original,scopes,status,options,close};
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
        f.original.query("INSERT INTO agents VALUES(?,?,5,'specialist','running',?)").run(id,f.scopes[4],NOW-1000);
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
});
