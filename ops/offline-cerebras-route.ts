import { constants } from 'node:fs';
import { open } from 'node:fs/promises';

export const cerebrasEndpoint = 'https://api.cerebras.ai/v1/chat/completions';
const route = '/v1/chat/completions';
const socketUrl = `http://benchmark.invalid${route}`;
const model = 'gpt-oss-120b';
const supported: Record<string, true> = {
  model: true, stream: true, messages: true, reasoning_effort: true, n: true, max_tokens: true,
  max_completion_tokens: true, temperature: true, top_p: true, stop: true, stream_options: true,
  tools: true, tool_choice: true, parallel_tool_calls: true, presence_penalty: true, frequency_penalty: true,
};

type Limits = {
  calls: number; requestBytes: number; requestBytesPerCall: number;
  outputTokens: number; outputTokensPerCall: number; wallMs: number;
};

// Call only from the host broker. The socket, never the credential or host
// network, is mounted in the Worker. No configuration or env var gets the key.
export async function readDesignatedCredential(path: string): Promise<string> {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const st = await file.stat();
    if (!st.isFile() || st.uid !== process.getuid?.() || (st.mode & 0o777) !== 0o600 || st.size > 4096) {
      throw new Error('expected an owner-held mode-0600 credential file');
    }
    const value = (await file.readFile('utf8')).trim();
    if (!/^[\x21-\x7e]+$/.test(value)) throw new Error('invalid designated credential format');
    return value;
  } finally {
    await file.close();
  }
}

// The stock completions adapter accepts this as its fetch option. Do not use
// process-global proxy variables or trust redirects, arbitrary URLs or headers.
export function workerCerebrasFetch(socket: string): typeof fetch {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    if (request.url !== cerebrasEndpoint || request.method !== 'POST') {
      throw new Error('outside the designated benchmark route');
    }
    return fetch(socketUrl, {
      unix: socket, method: 'POST', headers: { 'content-type': 'application/json' },
      body: request.body, signal: request.signal, redirect: 'error',
    });
  }) as typeof fetch;
}

async function readBounded(request: Request, max: number) {
  if (!request.body) throw new Error('missing body');
  const reader = request.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bytes = 0;
  let text = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > max) throw new Error('oversize body');
      text += decoder.decode(value, { stream: true });
    }
    return { bytes, body: JSON.parse(text + decoder.decode()) };
  } finally {
    await reader.cancel().catch(() => {});
  }
}

const fail = (status: number, error: string) => Response.json({ error }, { status });

// One broker per timed arm. Limits are explicit; there are no production
// defaults. Byte limit is cumulative accepted UTF-8 request bytes, not a claim
// about provider-side tokenization or hidden prompt overhead.
export function cerebrasHighHandler(key: string, limits: Limits, send: typeof fetch = fetch) {
  if (![limits.calls, limits.requestBytes, limits.requestBytesPerCall,
    limits.outputTokens, limits.outputTokensPerCall, limits.wallMs].every(
    n => Number.isSafeInteger(n) && n > 0 && n <= 2_147_483_647,
  ) || limits.requestBytesPerCall > limits.requestBytes || limits.outputTokensPerCall > limits.outputTokens) {
    throw new Error('explicit positive safe-integer benchmark limits required');
  }
  const stop = AbortSignal.timeout(limits.wallMs);
  let calls = 0, requestBytes = 0, outputTokens = 0;
  return async (request: Request): Promise<Response> => {
    const url = new URL(request.url);
    if (url.pathname !== route || url.search) return fail(404, 'route denied');
    if (request.method !== 'POST') return fail(405, 'method denied');
    if (stop.aborted) return fail(408, 'arm deadline');
    if (calls >= limits.calls || requestBytes >= limits.requestBytes || outputTokens >= limits.outputTokens) {
      return fail(429, 'arm budget exhausted');
    }
    if (request.headers.get('content-type')?.split(';', 1)[0] !== 'application/json') {
      return fail(415, 'expected JSON');
    }
    let decoded;
    try { decoded = await readBounded(request, Math.min(limits.requestBytesPerCall, limits.requestBytes - requestBytes)); }
    catch { return fail(400, 'invalid or oversize JSON'); }
    const { body, bytes } = decoded;
    if (!body || Object.keys(body).some(field => !Object.hasOwn(supported, field)) ||
        (body.tools !== undefined && (!Array.isArray(body.tools) ||
          body.tools.some((tool: { type?: unknown } | null) => tool?.type !== 'function')))) {
      return fail(400, 'unsupported provider fields or tools');
    }
    if (body.model !== model || body.reasoning_effort !== 'high' || body.stream !== true ||
      (body.n !== undefined && body.n !== 1) || !Array.isArray(body.messages)) {
      return fail(400, 'unexpected model, effort, tier, or request shape');
    }
    const caps = ['max_tokens', 'max_completion_tokens'].filter(field => Object.hasOwn(body, field));
    const output = body[caps[0]];
    if (caps.length !== 1 || !Number.isSafeInteger(output) || output < 1) return fail(400, 'missing exact output cap');
    // Reservation is synchronous and happens before the external request. A
    // provider failure, disconnect, or ambiguous response does not refund it.
    if (stop.aborted) return fail(408, 'arm deadline');
    if (calls >= limits.calls || requestBytes + bytes > limits.requestBytes ||
      output > limits.outputTokensPerCall || outputTokens + output > limits.outputTokens) {
      return fail(429, 'arm budget exhausted');
    }
    calls++;
    requestBytes += bytes;
    outputTokens += output;
    try {
      const response = await send(cerebrasEndpoint, {
        method: 'POST', redirect: 'error', headers: { authorization: `Bearer ${key}`, 'content-type': 'application/json' },
        body: JSON.stringify(body), signal: AbortSignal.any([stop, request.signal]),
      });
      if (!response.ok) {
        await response.body?.cancel();
        return fail(response.status, 'provider rejected request');
      }
      return new Response(response.body, { headers: { 'content-type': 'text/event-stream' } });
    } catch {
      return fail(stop.aborted ? 408 : 502, 'provider transport did not complete');
    }
  };
}
