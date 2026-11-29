import { expect, test } from 'bun:test';
import { chmod, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { cerebrasEndpoint, cerebrasHighHandler, readDesignatedCredential, workerCerebrasFetch } from './offline-cerebras-route';

const fakeKey = 'local-test-not-a-credential';
const limits = { requestBytesPerCall: 2048, outputTokensPerCall: 128, wallMs: 4000 };
const body = { model: 'gpt-oss-120b', reasoning_effort: 'high', stream: true,
  messages: [{ role: 'user', content: 'Fixture' }], max_completion_tokens: 128 };
const request = (payload: object, endpoint = cerebrasEndpoint) => new Request(endpoint, {
  method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(payload),
});

test('stock SDK High flows through private socket, with no Worker credential forwarded', async () => {
  const sdk = process.env.PNP_NATIVE_RUNTIME;
  if (!sdk) throw new Error('set PNP_NATIVE_RUNTIME to the pinned SDK');
  const dir = await mkdtemp(join(tmpdir(), 'pnp-cerebras-wire.'));
  const socket = join(dir, 'arm.sock');
  let forwarded = 0;
  const send = (async (url: string, options: RequestInit) => {
    forwarded++;
    expect(url).toBe(cerebrasEndpoint);
    expect(options.redirect).toBe('error');
    expect(new Headers(options.headers).get('authorization')).toBe(`Bearer ${fakeKey}`);
    const payload = JSON.parse(String(options.body));
    expect(payload.reasoning_effort).toBe('high');
    expect(payload.max_completion_tokens ?? payload.max_tokens).toBe(128);
    expect(payload.service_tier).toBeUndefined();
    expect(payload.tools?.[0]?.function?.name).toBe('eval');
    return new Response('data: {"id":"fixture","object":"chat.completion.chunk","model":"gpt-oss-120b","choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
  }) as typeof fetch;
  const server = Bun.serve({ unix: socket, fetch: cerebrasHighHandler(fakeKey, limits, send) });
  try {
    const scopedFetch = workerCerebrasFetch(socket);
    await expect(scopedFetch(request(body, 'https://example.com/v1/chat/completions'))).rejects.toThrow('outside');
    const from = (name: string) => import(Bun.resolveSync(name, sdk));
    const agent = '@oh-my-pi/pi-coding-agent';
    const [{ Settings, discoverAuthStorage }, { ModelRegistry }, { streamSimple }] = await Promise.all([
      from(agent), from(`${agent}/config/model-registry`), from('@oh-my-pi/pi-ai'),
    ]);
    expect(process.env.CEREBRAS_API_KEY).toBeUndefined();
    const settings = Settings.isolated({ 'models.offline': true, 'models.noJudge': true, 'models.noSpotlight': true });
    const auth = await discoverAuthStorage(join(dir, 'agent'), { settings });
    const workerMarker = 'socket-only-marker';
    auth.keys.setRuntime('cerebras', workerMarker);
    const mdl = new ModelRegistry(auth, undefined, { settings }).find('cerebras', 'gpt-oss-120b');
    expect(mdl?.baseUrl.replace(/\/$/, '')).toBe('https://api.cerebras.ai/v1');
    const result = await streamSimple(mdl, {
      messages: [{ role: 'user', content: 'Fixture', timestamp: 0 }],
      tools: [{ name: 'eval', description: 'Fixture function tool', parameters: { type: 'object', properties: {} } }],
    }, {
      apiKey: workerMarker, reasoning: 'high', maxTokens: 128, maxHttpAttempts: 1, fetch: scopedFetch,
    }).result();
    expect(result.errorMessage).toBeUndefined();
    expect(result.content.some((part: { type: string; text?: string }) => part.type === 'text' && part.text === 'OK')).toBe(true);
    expect(forwarded).toBe(1);
  } finally {
    await server.stop(true);
    await rm(dir, { recursive: true, force: true });
  }
}, 6000);

test('invalid route, shape and per-request caps prevent forwarding without retrying failures', async () => {
  let attempts = 0;
  const failedUpstream = (async () => { attempts++; throw new Error('ambiguous'); }) as typeof fetch;
  const handler = cerebrasHighHandler(fakeKey, limits, failedUpstream);
  expect((await handler(request(body, `${cerebrasEndpoint}?redirect=bypass`))).status).toBe(404);
  expect((await handler(request({ ...body, model: 'other-model' }))).status).toBe(400);
  expect((await handler(request({ ...body, reasoning_effort: 'low' }))).status).toBe(400);
  expect((await handler(request({ ...body, tools: [{ type:'web_search' }] }))).status).toBe(400);
  expect((await handler(request({ ...body, messages: ['x'.repeat(2048)] }))).status).toBe(400);
  expect((await handler(request({ ...body, max_tokens: 128 }))).status).toBe(400);
  expect((await handler(request({ ...body, max_completion_tokens: 129 }))).status).toBe(429);
  expect(attempts).toBe(0);
  expect((await handler(request(body))).status).toBe(502);
  expect(attempts).toBe(1);
});

test('independent requests continue beyond the former turn and cumulative budgets', async () => {
  let forwarded = 0;
  const upstream = (async () => { forwarded++; return new Response('data: [DONE]\n\n'); }) as typeof fetch;
  const handler = cerebrasHighHandler(fakeKey, limits, upstream);
  const content = 'x'.repeat(900);
  for (let i = 0; i < 9; i++) {
    const response = await handler(request({ ...body, messages: [{ role: 'user', content }] }));
    expect(response.status).toBe(200);
    await response.text();
  }
  expect(forwarded).toBe(9);
});

test('arm deadline aborts a request already handed off and rejects a new call', async () => {
  const upstream = (async (_url: string, options: RequestInit) => {
    const signal = options.signal!;
    if (signal.aborted) throw signal.reason;
    const { promise, reject } = Promise.withResolvers<Response>();
    signal.addEventListener('abort', () => reject(signal.reason), { once: true });
    return promise;
  }) as typeof fetch;
  const handler = cerebrasHighHandler(fakeKey, { ...limits, wallMs: 60 }, upstream);
  expect((await handler(request(body))).status).toBe(408);
  expect((await handler(request(body))).status).toBe(408);
});

test('host key reader rejects group access and symlink substitution', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'pnp-cerebras-key.'));
  try {
    const file = join(dir, 'private');
    await writeFile(file, `${fakeKey}\n`, { mode: 0o600 });
    await writeFile(join(dir, 'public'), fakeKey, { mode: 0o640 });
    await chmod(join(dir, 'public'), 0o640);
    await symlink(file, join(dir, 'link'));
    expect(await readDesignatedCredential(file)).toBe(fakeKey);
    await expect(readDesignatedCredential(join(dir, 'public'))).rejects.toThrow();
    await expect(readDesignatedCredential(join(dir, 'link'))).rejects.toThrow();
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
