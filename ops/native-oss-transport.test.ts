import { expect, test } from 'bun:test';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { loadNativeOssPin } from './native-oss-transport';

const runtime = new URL('../.workdir/native-runtime/', import.meta.url).pathname;
const sdk = '@oh-my-pi/pi-coding-agent';
const load = (name: string) => import(Bun.resolveSync(name, runtime));

test('only exact High is sent; 429 is transient and 402 closes the paid route', async () => {
  const root = await mkdtemp(join(tmpdir(), 'pnp-oss-wire-'));
  try {
    const [{ discoverAuthStorage, Settings }, { ModelRegistry }] = await Promise.all([
      load(sdk), load(`${sdk}/config/model-registry`),
    ]);
    const auth = await discoverAuthStorage(root, { settings: Settings.isolated() });
    const modelRegistry = new ModelRegistry(auth);
    const key = join(root, 'fixture');
    await writeFile(key, 'synthetic-provider-fixture\n', { mode: 0o600 });
    let stopped = 0;
    const sends: { url: string; redirect?: RequestRedirect; wire: unknown }[] = [];
    const send = (async (url: string, init: RequestInit) => {
      sends.push({ url, redirect: init.redirect, wire: await new Response(init.body).json() });
      return new Response('not copied to diagnostics', { status: sends.length === 1 ? 429 : 402 });
    }) as typeof fetch;
    const route = await loadNativeOssPin({ modelRegistry }, runtime, key, () => stopped++, send);
    const context = { messages: [{ role: 'user', content: 'fixture', timestamp: Date.now() }] } as const;
    const plain = { messages: [...context.messages] };
    const options = { maxTokens: 32 };
    const wrong = await route.stream(route.model, plain, {
      ...options, onPayload: () => ({ model: route.model.id, reasoning_effort: 'low', stream: true }),
    });
    expect((await wrong.result()).errorMessage).toContain('changed wire model or effort');
    expect(sends).toEqual([]);
    const limited = await route.stream(route.model, plain, options);
    expect((await limited.result()).stopReason).toBe('error');
    expect(sends).toHaveLength(1);
    expect(route.signal.aborted).toBe(false);
    const exhausted = await route.stream(route.model, plain, options);
    expect((await exhausted.result()).stopReason).toBe('error');
    expect(stopped).toBe(1);
    expect(() => route.stream(route.model, plain, options)).toThrow('HTTP 402');
    expect(sends).toHaveLength(2);
    for (const send of sends) {
      expect(send.url).toBe('https://api.cerebras.ai/v1/chat/completions');
      expect(send.redirect).toBe('error');
      expect(send.wire).toMatchObject({ model: 'gpt-oss-120b', reasoning_effort: 'high', stream: true });
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
