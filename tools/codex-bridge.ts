#!/usr/bin/env bun
import { isAbsolute, join } from "node:path";
import { pathToFileURL } from "node:url";
import type { AssistantMessage, UserMessage } from "@oh-my-pi/pi-ai";

const SDK_VERSION = "19.1.0";
const PROVIDER = "openai-codex";
const SOL_MODEL = "gpt-6.2-sol";
const API = "openai-codex-responses";
const ULTRAFAST = process.argv[2] === "--ultrafast";
const SERVICE_TIER = ULTRAFAST ? "ultrafast" : "priority";
const CODEX_BASE = "https://chatgpt.com/backend-api";
const CODEX_URL = `${CODEX_BASE}/codex/responses`;
const MAX_REQUEST_BYTES = 131_072;
const MAX_REPLY_BYTES = 2_097_152;
const MAX_HEADERLESS_SSE_BYTES = 8 * 1024 * 1024;
const DEADLINE_MS = 110_000; // The Erlang port gives the process a 120s wall limit.
const INVALID = { ok: false, error: "Invalid Codex bridge request" } as const;
const FAILURE = { ok: false, error: "Codex bridge request failed" } as const;
const LIMITED = { ok: false, limited: true, error: "Codex quota or rate limit reached" } as const;
const LIMIT_CODES: Record<string, true> = {
  usage_limit_reached: true,
  usage_not_included: true,
  rate_limit_exceeded: true,
  rate_limit_reached: true,
  insufficient_quota: true,
  quota_exceeded: true,
  slow_down: true,
};

const REASONING_LEVELS = ["minimal", "low", "medium", "high", "xhigh"] as const;
type Reasoning = (typeof REASONING_LEVELS)[number];
type PromptItem = { role: "user" | "assistant"; body: string };
type CompleteRequest = {
  op: "complete";
  account: number;
  model: string;
  reasoning: Reasoning;
  instruction: string;
  session: string;
  context: PromptItem[];
};
type RequestBody = { op: "refresh"; accounts: number[] } | CompleteRequest;
type Media = "sse" | "json" | "html" | "plain" | "missing" | "other";
type TierReadback = "ultrafast" | "default" | "auto" | "missing" | "other";
type Diagnostic = { phase: "http" | "stream" | "transport"; status?: number; media?: Media; tier_readback?: TierReadback };
type UsageLimit = {
  id: string;
  scope: { provider: string; modelId?: string; tier?: string; windowId?: string };
  window?: { id: string; durationMs?: number; resetsAt?: number };
  amount: {
    unit: string;
    used?: number;
    limit?: number;
    remaining?: number;
    usedFraction?: number;
    remainingFraction?: number;
  };
  status?: string;
};
type ResetCredit = {
  status?: string;
  expiresAt?: string;
  remainingCount?: number;
  usable?: boolean;
  clears?: string[];
  blocking?: string[];
};
type UsageReport = {
  provider: string;
  fetchedAt: number;
  limits: UsageLimit[];
  metadata?: Record<string, unknown>;
  resetCredits?: { availableCount: number; redeemableCount?: number; eligible?: boolean; credits?: ResetCredit[] };
};
type AccountUsage = { id: number; remaining: number; reset_expiry: number; reset_eligible: boolean };
type CredentialEntry = { id: number; provider: string; credential: unknown };
type SnapshotEntry = CredentialEntry & {
  blocks?: { providerKey: string; blockScope: string; blockedUntilMs: number }[];
};

function object(value: unknown): Record<string, unknown> | undefined {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function positiveId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function finite(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function fail(): never {
  throw new Error(FAILURE.error);
}

function promptItem(value: unknown): value is PromptItem {
  const item = object(value);
  return !!item && Object.keys(item).length === 2 &&
    (item.role === "user" || item.role === "assistant") &&
    typeof item.body === "string" && item.body.trim().length > 0;
}

function reasoningLevel(value: unknown): value is Reasoning {
  return REASONING_LEVELS.some(level => level === value);
}

async function readRequest(): Promise<RequestBody | undefined> {
  // The port writes a line but does not close stdin until after receiving the reply.
  const reader = Bun.stdin.stream().getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const pieces: string[] = [];
  let bytes = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      const newline = value.indexOf(10);
      const length = newline < 0 ? value.length : newline;
      bytes += length;
      if (bytes >= MAX_REQUEST_BYTES || (newline >= 0 && newline !== value.length - 1)) return;
      pieces.push(decoder.decode(value.subarray(0, length), { stream: newline < 0 }));
      if (newline >= 0) break;
    }
    const input = object(JSON.parse(pieces.join("")));
    if (!input) return;
    if (input.op === "refresh" && Object.keys(input).length === 2 &&
        Array.isArray(input.accounts) && input.accounts.every(positiveId)) {
      return { op: "refresh", accounts: [...new Set<number>(input.accounts)] };
    }
    if (input.op === "complete" && Object.keys(input).length === 7 && positiveId(input.account) &&
        typeof input.model === "string" && /^gpt-[a-z0-9][a-z0-9.-]{0,95}$/.test(input.model) &&
        reasoningLevel(input.reasoning) &&
        typeof input.instruction === "string" && typeof input.session === "string" &&
        input.session.length === 64 && !/[^0-9a-f]/.test(input.session) &&
        Array.isArray(input.context) && input.context.every(promptItem) &&
        input.context.at(-1)?.role === "user") {
      return { op: "complete", account: input.account, instruction: input.instruction,
        model: input.model, reasoning: input.reasoning, session: input.session, context: input.context };
    }
  } catch {
    return;
  } finally {
    void reader.cancel().catch(() => {});
  }
}

const networkFetch = globalThis.fetch;

async function loadBroker(account?: number) {
  const root = process.env.PNP_OMP_NODE_MODULES;
  const configured = process.env.OMP_AUTH_BROKER_URL;
  const token = process.env.OMP_AUTH_BROKER_TOKEN;
  if (!root || !isAbsolute(root) || !configured || !token || !/^[\x21-\x7e]+$/.test(token)) fail();
  const url = new URL(configured);
  const loopback = ["127.0.0.1", "[::1]", "localhost"].includes(url.hostname);
  if (url.username || url.password || url.search || url.hash ||
      !(url.protocol === "https:" || (url.protocol === "http:" && loopback))) fail();
  const base = url.href.replace(/\/+$/, "");
  const usage = `${base}/v1/usage?provider=${PROVIDER}`;
  const stale = `${base}/v1/usage/stale?provider=${PROVIDER}`;
  const snapshot = `${base}/v1/snapshot`;
  const credential = `${base}/v1/credential/${account}/refresh`;
  const allowed = account === undefined
    ? new Map([[stale, "POST"], [usage, "GET"]])
    : new Map([[snapshot, "GET"], [credential, "POST"]]);

  const packageRoot = (name: string) => join(root, "@oh-my-pi", name);
  async function sdk(name: string, file: string) {
    return import(pathToFileURL(join(packageRoot(name), "src", file)).href);
  }
  // Use only pinned SDK internals with the observed broker and SSE contracts.
  const packages = account === undefined ? ["pi-ai", "pi-utils"] : ["pi-ai", "pi-utils", "pi-catalog"];
  await Promise.all(packages.map(async name => {
    if ((await Bun.file(join(packageRoot(name), "package.json")).json()).version !== SDK_VERSION) fail();
  }));
  // No ambient SDK fetch: notably the Codex client-version NPM poll must not run.
  // Broker and inference each receive their own narrowly scoped callbacks below.
  globalThis.fetch = Object.assign(async () => fail(), { preconnect: () => fail() });
  // The SDK generates an install ID for Codex request metadata. Keep that
  // nonsecret file separate from Omp's config and credential state.
  process.env.PI_CONFIG_DIR = ".pnp-codex-bridge";
  const { setTransports } = await sdk("pi-utils", "logger.ts");
  setTransports({ file: false, console: false });
  const { AuthBrokerClient } = await sdk("pi-ai", "auth-broker/client.ts");
  const broker = new AuthBrokerClient({
    url: base,
    token,
    maxRetries: 0,
    fetchImpl: async (input: unknown, init?: RequestInit) => {
      if (typeof input !== "string" || !init || allowed.get(input) !== init.method ||
          new Headers(init.headers).get("authorization") !== `Bearer ${token}`) fail();
      allowed.delete(input);
      return networkFetch(input, { ...init, redirect: "error", keepalive: false });
    },
  });
  return { broker, sdk };
}

function percentRemaining(limit: UsageLimit): number | undefined {
  const amount = limit.amount;
  let value: number | undefined;
  if (amount.unit === "percent" && finite(amount.remaining)) value = amount.remaining;
  else if (finite(amount.remainingFraction)) value = 100 * amount.remainingFraction;
  else if (finite(amount.usedFraction)) value = 100 - 100 * amount.usedFraction;
  else if (finite(amount.limit) && amount.limit > 0) {
    if (finite(amount.remaining)) value = 100 * amount.remaining / amount.limit;
    else if (finite(amount.used)) value = 100 - 100 * amount.used / amount.limit;
  } else if (amount.unit === "percent" && finite(amount.used)) value = 100 - amount.used;
  return finite(value) ? Math.max(0, Math.min(100, value)) : undefined;
}

function mainWindow(limit: UsageLimit): boolean {
  return limit.scope.provider === PROVIDER && limit.scope.modelId === undefined &&
    (limit.id === `${PROVIDER}:primary` || limit.id === `${PROVIDER}:secondary`);
}

function isAssistantWindow(limit: UsageLimit): boolean {
  const id = limit.window?.id ?? limit.scope.windowId;
  const duration = limit.window?.durationMs;
  return id === "5h" || id === "7d" || (finite(duration) &&
    (Math.abs(duration - 18_000_000) <= 60_000 || Math.abs(duration - 604_800_000) <= 60_000));
}

function resetNotice(report: UsageReport, now: number, lowMainWindows: string[]) {
  const inventory = report.resetCredits;
  let expiry = 0;
  let selected: ResetCredit | undefined;
  if (inventory && inventory.availableCount > 0) {
    for (const credit of inventory.credits ?? []) {
      if (credit.remainingCount !== undefined && credit.remainingCount <= 0) continue;
      if (credit.status === "redeemed" || credit.status === "expired") continue;
      if (credit.status !== undefined && credit.status !== "available" && (credit.remainingCount ?? 0) <= 0) continue;
      const at = credit.expiresAt ? Date.parse(credit.expiresAt) : NaN;
      if (at > now && (expiry === 0 || at < expiry)) {
        expiry = at;
        selected = credit;
      }
    }
  }
  // In 19.1.0, Codex usage copies the provider's redeemable count and available
  // entries from the read-only reset list. Unknown or explicitly unusable isn't eligible.
  const eligible = lowMainWindows.length > 0 && selected !== undefined && inventory?.eligible !== false &&
    inventory?.redeemableCount !== 0 && selected.usable !== false && !selected.blocking?.length &&
    (selected.usable === true || selected.status === "available") &&
    (!selected.clears?.length || selected.clears.some(id => lowMainWindows.includes(id)));
  return { reset_expiry: expiry, reset_eligible: eligible };
}

function accountUsage(report: UsageReport, id: number, now: number): AccountUsage | undefined {
  // Refresh reports conservative Sol/main account usage, not model entitlement.
  const hasPlanWindows = report.limits.some(mainWindow);
  const meters = object(report.metadata?.meterStates);
  let main = false;
  const lowMainWindows: string[] = [];
  let remaining = 100;
  for (const limit of report.limits) {
    if (limit.scope.provider !== PROVIDER) continue;
    const model = limit.scope.modelId?.trim().toLowerCase().replace(/[\s_]+/g, "-");
    const plan = mainWindow(limit) || (!hasPlanWindows && model === undefined && limit.id === `${PROVIDER}:spend-cap`);
    if (!plan && model !== SOL_MODEL) continue;
    const resetAt = limit.window?.resetsAt;
    if (finite(resetAt) && report.fetchedAt < resetAt && resetAt <= now) return;
    const amount = percentRemaining(limit);
    const scopedRemaining = limit.status === "exhausted" ? 0 : amount;
    if (scopedRemaining === undefined) return;
    if (plan) {
      main = true;
      if (amount !== undefined && amount <= 10 && mainWindow(limit) && isAssistantWindow(limit)) {
        lowMainWindows.push(limit.id);
      }
    }
    const meter = plan ? object(meters?.chat) ?? report.metadata : object(meters?.[limit.scope.tier ?? ""]);
    remaining = Math.min(remaining, meter?.allowed === false || meter?.limitReached === true ? 0 : scopedRemaining);
  }
  if (!main) return;
  return { id, remaining, ...resetNotice(report, now, lowMainWindows) };
}

async function refresh(accounts: number[], signal: AbortSignal) {
  const { broker } = await loadBroker();
  const startedAt = performance.now();
  // Calling the SDK client directly requires a successful invalidation response.
  // RemoteAuthCredentialStore.invalidateUsageCache() instead swallows failures.
  if ((await broker.notifyUsageStale(PROVIDER, signal)).ok !== true) fail();
  const live: { reports: UsageReport[]; generatedAt: number } = await broker.fetchUsage({
    provider: PROVIDER, maxAccountsPerProvider: accounts.length, signal,
  });
  if (!finite(live.generatedAt) || live.generatedAt <= 0) fail();
  // Both report times are broker-clock values. Bound their age by this
  // round trip (plus a one-second allowance for clock granularity/drift),
  // independent of host-to-broker clock offset.
  const oldestAt = live.generatedAt - Math.ceil(performance.now() - startedAt) - 1_000;
  const now = Math.max(Date.now(), live.generatedAt);
  const requested = new Set(accounts);
  const candidates = new Map<number, AccountUsage>();
  const ambiguous = new Set<number>();
  const seen = new Set<number>();
  for (const report of live.reports) {
    if (report.provider !== PROVIDER) continue;
    const id = report.metadata?.credentialId;
    const merged = report.metadata?.credentialIds;
    // The broker can merge limits from several rows into one report without
    // preserving each limit's source or timestamp. Don't route on that evidence.
    if (Array.isArray(merged) && merged.some(other => other !== id)) {
      for (const other of merged) if (positiveId(other)) ambiguous.add(other);
      if (positiveId(id)) ambiguous.add(id);
      continue;
    }
    if (!positiveId(id) || !requested.has(id)) continue;
    if (seen.has(id)) ambiguous.add(id);
    seen.add(id);
    if (!finite(report.fetchedAt) || report.fetchedAt <= 0 ||
        report.fetchedAt < oldestAt || report.fetchedAt > live.generatedAt) continue;
    const usage = accountUsage(report, id, now);
    if (usage) candidates.set(id, usage);
  }
  const results: AccountUsage[] = [];
  for (const id of accounts) {
    const usage = candidates.get(id);
    if (usage && !ambiguous.has(id)) results.push(usage);
  }
  return { ok: true, accounts: results };
}

function oauth(entry: CredentialEntry, id: number) {
  const credential = object(entry.credential);
  if (entry.id !== id || entry.provider !== PROVIDER || !credential || credential.type !== "oauth" ||
      credential.refresh !== "__remote__" || typeof credential.access !== "string" || !credential.access ||
      !finite(credential.expires)) fail();
  return { access: credential.access, expires: credential.expires, accountId: credential.accountId };
}

function quotaCode(value: unknown): boolean {
  const fields = object(value);
  return (typeof fields?.code === "string" && Object.hasOwn(LIMIT_CODES, fields.code)) ||
    (typeof fields?.type === "string" && Object.hasOwn(LIMIT_CODES, fields.type));
}

function retryAt(raw: string | null, now: number): number | undefined {
  if (!raw) return;
  let at: number;
  if (/^\d+$/.test(raw)) at = now + Number(raw) * 1000;
  else if (/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(raw)) {
    at = Date.parse(raw);
    if (!Number.isFinite(at) || new Date(at).toUTCString() !== raw) return;
  } else return;
  return Number.isSafeInteger(at) && at >= now ? at : undefined;
}

async function errorBody(response: Response): Promise<unknown> {
  const reader = response.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let bytes = 0;
  let text = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return JSON.parse(text + decoder.decode());
      bytes += value.length;
      if (bytes > 65_536) return;
      text += decoder.decode(value, { stream: true });
    }
  } catch {
    return;
  } finally {
    void reader.cancel().catch(() => {});
  }
}

function tokenCount(value: unknown): number {
  return value === 0 || positiveId(value) ? value : -1;
}

// The SDK requires accounting and timestamps on AssistantMessage; neither is
// historical evidence here or serialized as part of an assistant input item.
const historyUsage: AssistantMessage["usage"] = {
  input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
};

function sdkHistory(request: CompleteRequest): (UserMessage | AssistantMessage)[] {
  return request.context.map<UserMessage | AssistantMessage>((item, index) => item.role === "user"
    ? { role: "user", content: item.body, timestamp: index === request.context.length - 1 ? Date.now() : 0 }
    : {
      role: "assistant", content: [{ type: "text", text: item.body }],
      api: API, provider: PROVIDER, model: request.model, stopReason: "stop", usage: historyUsage, timestamp: 0,
    });
}

const PAYLOAD_FIELDS: Record<string, true> = {
  model: true, store: true, stream: true, service_tier: true, reasoning: true,
  prompt_cache_key: true, input: true, include: true, client_metadata: true,
};

function textPart(item: Record<string, unknown>, type: "input_text" | "output_text") {
  if (!Array.isArray(item.content) || item.content.length !== 1) return;
  const part = object(item.content[0]);
  if (!part || part.type !== type || typeof part.text !== "string") return;
  if (type === "input_text" ? Object.keys(part).length !== 2 :
      Object.keys(part).length !== 3 || !Array.isArray(part.annotations) || part.annotations.length !== 0) return;
  return part.text;
}

function validatePayload(payload: unknown, request: CompleteRequest) {
  const body = object(payload);
  const reasoning = object(body?.reasoning);
  if (!body || !Object.keys(body).every(key => Object.hasOwn(PAYLOAD_FIELDS, key)) ||
      body.model !== request.model || body.store !== false || body.stream !== true ||
      body.service_tier !== SERVICE_TIER ||
      reasoning?.effort !== request.reasoning || Object.keys(reasoning).length !== 1 ||
      body.prompt_cache_key !== request.session || !Array.isArray(body.input)) fail();

  // Codex prepends base instructions, with an ID derived from the thread key
  // and instruction text. The remaining items must be plain role-marked text
  // in order, not tool calls, reasoning, or references to prior responses.
  const offset = request.instruction.trim().length > 0 ? 1 : 0;
  if (body.input.length !== request.context.length + offset) fail();
  if (offset) {
    const base = object(body.input[0]);
    const metadata = object(base?.internal_chat_message_metadata_passthrough);
    const kinds = metadata?.content_item_kinds;
    if (!base || Object.keys(base).length !== 5 || base.type !== "message" || base.role !== "developer" ||
        typeof base.id !== "string" || !base.id.startsWith("msg_") ||
        textPart(base, "input_text") === undefined || !metadata || Object.keys(metadata).length !== 1 ||
        !Array.isArray(kinds) || kinds.length !== 1 || kinds[0] !== "model.base_instructions") fail();
  }
  for (let index = 0; index < request.context.length; index++) {
    const item = object(body.input[index + offset]);
    const role = request.context[index].role;
    if (!item || item.role !== role) fail();
    if (role === "user") {
      if (Object.keys(item).length !== 2 || textPart(item, "input_text") === undefined) fail();
    } else if (Object.keys(item).length !== 4 || item.type !== "message" || item.status !== "completed" ||
        textPart(item, "output_text") === undefined) fail();
  }
  // Do not request encrypted reasoning, which the SDK asks for by default.
  body.include = [];
  return body.service_tier;
}

function responseMedia(header: string | null): Media {
  if (header === null) return "missing";
  const essence = header.split(";", 1)[0].trim().toLowerCase();
  if (essence === "text/event-stream") return "sse";
  if (essence === "application/json" || /^application\/[a-z0-9!#$&^_.+-]+\+json$/.test(essence)) return "json";
  if (essence === "text/html" || essence === "application/xhtml+xml") return "html";
  if (essence === "text/plain") return "plain";
  return "other";
}

function boundHeaderlessSse(response: Response): Response {
  const body = response.body;
  if (!body) return response;
  let bytes = 0;
  const bounded = body.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      bytes += chunk.byteLength;
      if (bytes > MAX_HEADERLESS_SSE_BYTES) fail();
      controller.enqueue(chunk);
    },
  }));
  return new Response(bounded, { status: response.status, headers: response.headers });
}

async function complete(request: CompleteRequest, deadline: AbortSignal) {
  if (ULTRAFAST && request.model !== SOL_MODEL) return INVALID;
  const { broker, sdk } = await loadBroker(request.account);
  const { getBundledModel } = await sdk("pi-catalog", "models.ts");
  const { requireSupportedEffort } = await sdk("pi-catalog", "model-thinking.ts");
  const { CODEX_CLIENT_VERSION, OPENAI_HEADERS, codexRoutingHint, getCodexAccountId } =
    await sdk("pi-catalog", "wire/codex.ts");
  // Pins the SDK's advertised client version without touching the local version cache.
  process.env.PI_AI_CODEX_CLIENT_VERSION = CODEX_CLIENT_VERSION;
  const { streamOpenAICodexResponses } = await sdk("pi-ai", "providers/openai-codex-responses.ts");
  const { parseTextSignature } = await sdk("pi-ai", "providers/openai-shared.ts");
  let model = getBundledModel(PROVIDER, request.model);
  if (!model && request.model === SOL_MODEL) {
    // Sole exception: this previously approved route has exact model dimensions
    // in 19.1.0 but no bundled Codex row. Apply Codex policy, never API compat.
    const dimensions = getBundledModel("openai", SOL_MODEL);
    if (dimensions?.id !== SOL_MODEL) fail();
    const { buildModel } = await sdk("pi-catalog", "build.ts");
    model = buildModel({
      id: SOL_MODEL, name: dimensions.name, provider: PROVIDER, api: API, baseUrl: CODEX_BASE,
      reasoning: true, input: ["text"], preferWebsockets: false,
      contextWindow: dimensions.contextWindow, maxTokens: dimensions.maxTokens,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    });
  }
  if (!model || model.id !== request.model || model.provider !== PROVIDER || model.api !== API ||
      model.baseUrl !== CODEX_BASE || (model.requestModelId ?? model.id) !== request.model ||
      (model.kind !== undefined && model.kind !== "chat") || !model.input.includes("text")) fail();
  // The wire check below also rejects a supported effort mapped to a different
  // spelling by the SDK. No clipped or implicit effort is allowed.
  requireSupportedEffort(model, request.reasoning);
  // The pinned bundle has no account catalog. Enable only for a generation
  // whose exact Sol route and configured accounts were qualified by the operator.
  if (ULTRAFAST && model.serviceTiers === undefined) {
    model = { ...model, serviceTiers: [SERVICE_TIER] };
  }
  const { shouldSendServiceTier } = await sdk("pi-ai", "types.ts");
  if (!shouldSendServiceTier(SERVICE_TIER, model)) fail();
  const { quotaTierFor } = await sdk("pi-catalog", "compat/behavior.ts");
  const quotaScope = quotaTierFor(PROVIDER, request.model);
  if (quotaScope !== "chat" && quotaScope !== "spark") fail();

  const snapshot = await broker.fetchSnapshot({ signal: deadline });
  if (snapshot.status !== 200 || !finite(snapshot.snapshot.serverNowMs) || snapshot.snapshot.serverNowMs <= 0) fail();
  const matches: SnapshotEntry[] = snapshot.snapshot.credentials.filter(
    (entry: CredentialEntry) => entry.id === request.account,
  );
  if (matches.length !== 1) fail();
  const entry = matches[0];
  for (const block of entry.blocks ?? []) {
    if (block.providerKey !== `${PROVIDER}:oauth` && block.providerKey !== PROVIDER) continue;
    // Chat and Spark spend separate meters. Fail closed on shared, global,
    // legacy and unknown applicable holds.
    if ((block.blockScope === "chat" || block.blockScope === "spark") && block.blockScope !== quotaScope) continue;
    if (!finite(block.blockedUntilMs) || block.blockedUntilMs > snapshot.snapshot.serverNowMs) fail();
  }
  let credential = oauth(entry, request.account);
  if (credential.expires <= Date.now() + 30_000) {
    const result = await broker.refreshCredential(request.account, deadline);
    credential = oauth(result.entry, request.account);
  }
  const accountId: unknown = getCodexAccountId(credential.access);
  if (credential.expires <= Date.now() || typeof accountId !== "string" || !accountId ||
      (credential.accountId !== undefined && credential.accountId !== accountId)) fail();

  const stop = new AbortController();
  const signal = AbortSignal.any([deadline, stop.signal]);
  let sent = false;
  let routingHint: string | undefined;
  let limited = false;
  let retry_at: number | undefined;
  let completed = false;
  let input_tokens = -1;
  let output_tokens = -1;
  let cached_input_tokens = -1;
  let cache_write_tokens = -1;
  let first_token_ms = -1;
  let postStarted: number | undefined;
  let diagnostic: Diagnostic = { phase: "transport" };
  const rejected = () => ({ ...FAILURE, diagnostic });
  const rejectStream = () => stop.abort(new Error(FAILURE.error));
  const stream = streamOpenAICodexResponses(
    model,
    { systemPrompt: request.instruction, messages: sdkHistory(request) },
    {
      apiKey: credential.access, reasoning: request.reasoning, reasoningSummary: null, preferWebsockets: false,
      serviceTier: SERVICE_TIER,
      responsesLite: false, sessionId: request.session, cacheRetention: "short", codexSseMaxAttempts: 1, signal,
      onPayload: (payload: unknown) => {
        routingHint = codexRoutingHint(request.model, validatePayload(payload, request));
      },
      fetch: async (input: unknown, init?: RequestInit) => {
        // Consume the permit before validation or I/O. No retry, replay, redirect,
        // credential switch, or provider fallback can cross this boundary.
        if (sent) {
          rejectStream();
          fail();
        }
        sent = true;
        const headers = new Headers(init?.headers);
        if (signal.aborted || input !== CODEX_URL || init?.method !== "POST" ||
            headers.get("authorization") !== `Bearer ${credential.access}` ||
            headers.get("chatgpt-account-id") !== accountId ||
            routingHint === undefined || headers.get(OPENAI_HEADERS.ROUTING_HINT) !== routingHint ||
            headers.get("session-id") !== request.session ||
            headers.get("accept") !== "text/event-stream" || headers.has("x-codex-turn-state")) fail();
        postStarted = performance.now();
        const response = await networkFetch(input, { ...init, redirect: "error", keepalive: false });
        const media = responseMedia(response.headers.get("content-type"));
        const isSse = response.status === 200 && (media === "sse" || media === "missing");
        diagnostic = { phase: isSse ? "stream" : "http", status: response.status, media };
        retry_at = retryAt(response.headers.get("retry-after"), Date.now());
        // The Codex endpoint can omit Content-Type. In that case give the SDK
        // bounded bytes, not a synthetic header. Only a settled Codex stream
        // can confirm the request; explicit non-SSE media still fails closed.
        if (isSse) return media === "missing" ? boundHeaderlessSse(response) : response;
        if (response.status === 429) limited = true;
        else if (response.status >= 400 && response.status < 500) {
          const error = object(await errorBody(response));
          limited = quotaCode(error?.error) || quotaCode(error?.detail) || quotaCode(error);
        }
        if (!response.bodyUsed) void response.body?.cancel().catch(() => {});
        rejectStream(); // Don't pass HTTP error bodies to SDK diagnostics/dumps.
        fail();
      },
      onSseEvent: ({ data }: { data: string }) => {
        let event: Record<string, unknown> | undefined;
        if (data === "" || data === "[DONE]") return;
        try {
          event = object(JSON.parse(data));
        } catch {
          if (diagnostic.media === "missing") rejectStream();
          return;
        }
        if (!event || typeof event.type !== "string") {
          if (diagnostic.media === "missing") rejectStream();
          return;
        }
        const response = object(event.response);
        if (event.type === "error" || event.type === "response.failed") {
          limited = quotaCode(event.error) || quotaCode(response?.error) || quotaCode(event);
          rejectStream();
        } else if (response?.model !== undefined && response.model !== request.model) {
          rejectStream();
        } else if (event.type === "response.refusal.delta" || event.type === "response.refusal.done" ||
                   event.type === "response.incomplete") {
          rejectStream();
        } else if (event.type === "response.output_text.delta") {
          if (first_token_ms === -1 && postStarted !== undefined &&
              typeof event.delta === "string" && event.delta.length > 0) {
            first_token_ms = Math.floor(performance.now() - postStarted);
          }
        } else if (event.type === "response.output_item.done") {
          const item = object(event.item);
          if (Array.isArray(item?.content) && item.content.some(part => object(part)?.type === "refusal")) {
            rejectStream();
          }
        } else if (event.type === "response.completed" || event.type === "response.done") {
          // Codex need not echo a model; when present it must agree (checked above).
          completed = response?.status === "completed";
          if (ULTRAFAST) {
            const tier = response?.service_tier;
            // Codex OAuth can echo default/auto or omit the served tier even
            // on premium turns. Don't treat those echoes as verified serving.
            const readback = tier === undefined ? "missing" :
              tier === "ultrafast" || tier === "default" || tier === "auto" ? tier : "other";
            diagnostic.tier_readback = readback;
            if (readback === "other") rejectStream();
          }
          const usage = object(response?.usage);
          input_tokens = tokenCount(usage?.input_tokens);
          output_tokens = tokenCount(usage?.output_tokens);
          const details = object(usage?.input_tokens_details);
          cached_input_tokens = tokenCount(details?.cached_tokens);
          cache_write_tokens = tokenCount(details?.cache_write_tokens);
        }
      },
    },
  );
  // Don't relay deltas; require each text block to have been finalized by an
  // output_item.done event as well as a completed response terminal event.
  const finalizedText = new Set<number>();
  let result;
  try {
    for await (const event of stream) {
      if (event.type === "text_end") finalizedText.add(event.contentIndex);
    }
    result = await stream.result();
  } catch {
    if (!limited) return rejected();
  }
  if (limited) return { ...LIMITED, diagnostic, ...(retry_at === undefined ? {} : { retry_at }) };
  if (diagnostic.phase !== "stream" || !completed || signal.aborted || result?.stopReason !== "stop" ||
      result.model !== request.model || result.provider !== PROVIDER || result.api !== API) return rejected();
  const pieces: string[] = [];
  for (const [index, block] of result.content.entries()) {
    if (block.type === "text") {
      if (!finalizedText.has(index) || !block.textSignature) return rejected();
      const phase = parseTextSignature(block.textSignature)?.phase;
      if (phase === undefined || phase === "final_answer") pieces.push(block.text);
    } else if (block.type !== "thinking") return rejected();
  }
  const body = pieces.join("");
  if (!body.trim()) return rejected();
  return { ok: true, body, input_tokens, output_tokens, cached_input_tokens, cache_write_tokens, first_token_ms,
    ...(ULTRAFAST ? { tier_readback: diagnostic.tier_readback } : {}) };
}

async function run() {
  if (process.argv.length !== (ULTRAFAST ? 3 : 2)) return INVALID;
  const request = await readRequest();
  if (!request) return INVALID;
  try {
    const signal = AbortSignal.timeout(DEADLINE_MS);
    return request.op === "refresh" ? await refresh(request.accounts, signal) : await complete(request, signal);
  } catch {
    return FAILURE;
  }
}

const line = `${JSON.stringify(await run())}\n`;
await Bun.write(Bun.stdout, Buffer.byteLength(line) <= MAX_REPLY_BYTES ? line : `${JSON.stringify(FAILURE)}\n`);
