import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import type { StreamFn } from '@oh-my-pi/pi-agent-core';
import type { AgentSession } from '@oh-my-pi/pi-coding-agent';

const endpoint = 'https://api.cerebras.ai/v1/chat/completions';
const modelId = 'gpt-oss-120b';
const baseUrl = 'https://api.cerebras.ai/v1';

export interface NativeOssPin {
  readonly model: NonNullable<AgentSession['model']>;
  readonly thinkingLevel: 'high';
  readonly signal: AbortSignal;
  readonly stream: StreamFn;
}

async function readKey(path: string): Promise<string> {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await file.stat();
    if (!stat.isFile() || stat.uid !== process.getuid?.() || (stat.mode & 0o777) !== 0o600 || stat.size > 4096) {
      throw new Error('expected an owner-held mode-0600 Cerebras credential');
    }
    const key = (await file.readFile('utf8')).trim();
    if (!/^[\x21-\x7e]+$/.test(key)) throw new Error('invalid Cerebras credential format');
    return key;
  } finally {
    await file.close();
  }
}

// One per owning Main, shared by the native OSS trees only. The owner cancels
// those trees on the signal; requests already in flight abort at the transport.
export async function nativeOssTransport(keyPath: string, send: typeof fetch = fetch) {
  const key = await readKey(keyPath);
  const unavailable = new AbortController();
  const scopedFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    unavailable.signal.throwIfAborted();
    const request = new Request(input, init);
    if (request.url !== endpoint || request.method !== 'POST') throw new Error('unexpected Cerebras endpoint');
    const signal = AbortSignal.any([unavailable.signal, request.signal]);
    const response = await send(endpoint, {
      method: 'POST', redirect: 'error', body: request.body, signal,
      headers: { authorization: `Bearer ${key}`, 'content-type': 'application/json' },
    });
    if (response.status === 402) {
      // PaymentRequired is account exhaustion. A 429 token/request bucket is
      // transient and does not park the account for subsequent new grants.
      unavailable.abort(new Error('Cerebras account limit reached (HTTP 402)'));
    }
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      unavailable.signal.throwIfAborted();
      return Response.json({ error: { message: 'Cerebras rejected request' } }, { status: response.status });
    }
    return response;
  }) as typeof fetch;
  return { fetch: scopedFetch, unavailable: unavailable.signal };
}

export async function loadNativeOssPin(
  session: Pick<AgentSession, 'modelRegistry'>, runtime: string, keyPath: string, onLimit: () => void, send = fetch,
): Promise<NativeOssPin> {
  const matches = (model: AgentSession['model']): model is NativeOssPin['model'] =>
    model?.provider === 'cerebras' && model.id === modelId && model.api === 'openai-completions' &&
    model.transport !== 'pi-native' && model.baseUrl.replace(/\/$/, '') === baseUrl;
  const model = session.modelRegistry.find('cerebras', modelId);
  if (!matches(model)) throw new Error('exact Cerebras catalog route unavailable');
  const adapter = Bun.resolveSync('@oh-my-pi/pi-ai/providers/openai-completions', runtime);
  const { streamOpenAICompletions } = await import(adapter);
  const transport = await nativeOssTransport(keyPath, send);
  transport.unavailable.addEventListener('abort', () => {
    try { onLimit(); } catch { /* Reporting must not affect ordinary dispatch. */ }
  }, { once: true });
  const stream: StreamFn = (active, context, options) => {
    transport.unavailable.throwIfAborted();
    if (!matches(active)) throw new Error('native OSS stream refused an unexpected model route');
    return streamOpenAICompletions(active, context, {
      ...options,
      apiKey: 'pnp-host-transport-marker',
      reasoning: 'high',
      maxHttpAttempts: 1,
      fallbacks: undefined,
      fetch: transport.fetch,
      onPayload: async (payload: unknown) => {
        const wire = (await options?.onPayload?.(payload, active)) ?? payload;
        if (!wire || typeof wire !== 'object' || !('model' in wire) || wire.model !== modelId ||
            !('reasoning_effort' in wire) || wire.reasoning_effort !== 'high' ||
            !('stream' in wire) || wire.stream !== true) {
          throw new Error('native OSS stream refused a changed wire model or effort');
        }
        return wire;
      },
    });
  };
  return { model, thinkingLevel: 'high', signal: transport.unavailable, stream };
}
