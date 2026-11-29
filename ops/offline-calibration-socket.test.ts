import { expect, test } from 'bun:test';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { cerebrasEndpoint, cerebrasHighHandler } from './offline-cerebras-route';

const child = `
import {cerebrasEndpoint, workerCerebrasFetch} from '/ctl/offline-cerebras-route.ts';
if (process.env.CEREBRAS_API_KEY || await Bun.file('/host-only-key').exists()) process.exit(10);
let direct = false;
try { await fetch('http://192.0.2.1/', {signal:AbortSignal.timeout(700)}); direct = true } catch {}
if (direct) process.exit(11);
const result = await workerCerebrasFetch('/inference.sock')(cerebrasEndpoint, {
  method:'POST', headers:{authorization:'Bearer worker-marker', 'content-type':'application/json'},
  body:JSON.stringify({model:'gpt-oss-120b', reasoning_effort:'high', max_tokens:32, stream:true, messages:[]}),
});
if (!result.ok || (await result.text()) !== 'data: [DONE]\\n\\n') process.exit(12);
`;

test('a networkless child reaches only the host Unix socket, not a host key or network', async () => {
  const bwrap = process.env.PNP_ISOLATION_BWRAP;
  if (!bwrap) throw new Error('set PNP_ISOLATION_BWRAP to the pinned Bubblewrap');
  const dir = await mkdtemp('/tmp/pnp-cerebras-ns.');
  const socket = join(dir, 'sock');
  let forwarded = 0;
  const fakeUpstream = (async (url: string, init: RequestInit) => {
    expect(url).toBe(cerebrasEndpoint);
    expect(new Headers(init.headers).get('authorization')).toBe('Bearer host-fixture');
    forwarded++;
    return new Response('data: [DONE]\n\n');
  }) as typeof fetch;
  const server = Bun.serve({ unix: socket, fetch: cerebrasHighHandler('host-fixture', {
    calls: 1, requestBytes: 1024, requestBytesPerCall: 1024, outputTokens: 32, outputTokensPerCall: 32, wallMs: 4000,
  }, fakeUpstream) });
  try {
    const proc = Bun.spawn([bwrap, '--unshare-all', '--new-session', '--die-with-parent', '--clearenv',
      '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--ro-bind', '/nix/store', '/nix/store',
      '--ro-bind', import.meta.dir, '/ctl', '--ro-bind', socket, '/inference.sock',
      '--setenv', 'BUN_BE_BUN', '1', '--chdir', '/tmp', '--', process.execPath, '-e', child],
      { stdin:'ignore', stdout:'inherit', stderr:'inherit' });
    expect(await proc.exited).toBe(0);
    expect(forwarded).toBe(1);
  } finally {
    await server.stop(true);
    await rm(dir, { recursive:true, force:true });
  }
}, 6000);
