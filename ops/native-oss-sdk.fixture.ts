import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import type { Api, FetchImpl, Model } from '@oh-my-pi/pi-ai';
import type * as AiSdk from '@oh-my-pi/pi-ai';
import type * as CodexResponsesSdk from '@oh-my-pi/pi-ai/providers/openai-codex-responses';
import type * as CodingSdk from '@oh-my-pi/pi-coding-agent';
import type { AsyncJob } from '@oh-my-pi/pi-coding-agent/async/job-manager';
import type * as ModelRegistrySdk from '@oh-my-pi/pi-coding-agent/config/model-registry';
import type * as LifecycleSdk from '@oh-my-pi/pi-coding-agent/registry/agent-lifecycle';
import type * as SessionSdk from '@oh-my-pi/pi-coding-agent/session/session-manager';
import { loadNativeOssPin } from './native-oss-transport';

const sdk = join(import.meta.dir, '../.workdir/native-runtime.candidate');
const source = resolve(import.meta.dir, '..');
const deskHelper = join(import.meta.dir, 'native-oss-sdk.fixture.py');
const agent = '@oh-my-pi/pi-coding-agent';
const ai = '@oh-my-pi/pi-ai';
const oss = { provider: 'cerebras', id: 'gpt-oss-120b', api: 'openai-completions', baseUrl: 'https://api.cerebras.ai/v1' } as const;
const sol = { provider: 'openai-codex', id: 'gpt-6.2-sol', api: 'openai-codex-responses', baseUrl: 'https://fixture.invalid/backend-api' } as const;
const ossSelector = `${oss.provider}/${oss.id}`;
const solIdentity = `${sol.provider}/${sol.id}`;
const solSelector = `${solIdentity}:high`;
const ossKey = 'native-oss-fixture-key';
const solKey = `fixture.${Buffer.from(JSON.stringify({ 'https://api.openai.com/auth': { chatgpt_account_id: 'native-fixture' } })).toString('base64url')}.unsigned`;
const prompts = {
  root: 'PIN_FIXTURE_ROOT_ASSIGNMENT',
  leaf: 'PIN_FIXTURE_LEAF_ASSIGNMENT',
  stale: 'PIN_FIXTURE_STALE_ASSIGNMENT',
  unavailable: 'PIN_FIXTURE_UNAVAILABLE_ASSIGNMENT',
  control: 'PIN_FIXTURE_SOL_ASSIGNMENT',
};
const outputs = {
  root: 'PIN_FIXTURE_ROOT_SAW_CHILD',
  leaf: 'PIN_FIXTURE_ACTUAL_CHILD_RESULT',
  stale: 'PIN_FIXTURE_STALE_GENERATION_REJECTED',
  control: 'PIN_FIXTURE_ORDINARY_SOL_RESULT',
};
const unavailableMessage = 'fixture exact Cerebras route is unavailable';
const finishReason = 'missing_lemma';
const finishEvidence = 'Local native fixture: unresolved proof premise.';
const finishArgs = { action: 'finish', reason: finishReason, evidence: finishEvidence };
const finishCall = 'call_fixture_finish';
const staleFinishCall = 'call_fixture_stale_finish';
const leadPrefix = 'lead_complete_';
type Grant = { run: string; lease: string; gap: string };
type Journal = {
  queue: [lease: string, reason: string, program: string | null][];
  leads: [lease: string, closed: string | null, phase: string, reason: string | null, evidence: string | null][];
};

type TaskReceipt = {
  isError?: boolean;
  content: { type: string; text?: string }[];
  details?: { async?: { jobId: string; type: string }; progress?: { id: string }[] };
};
interface PinnedTaskTool {
  execute(id: string, params: unknown, signal?: AbortSignal): Promise<TaskReceipt>;
  executePinned(id: string, params: unknown, pin: {
    model: Model<Api>;
    thinkingLevel: 'high';
    signal: AbortSignal;
    rootEvalTool?: string;
  }, abortSignal?: AbortSignal): Promise<TaskReceipt>;
}

function require(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

function taskParams(name: string, task: string, model?: string, tools?: string[]) {
  return {
    context: 'Disposable native SDK smoke; use only the scripted fixture tools.',
    tasks: [{ name, agent: 'task', solutionSpace: 'Only return the scripted fixture result.', task,
      ...(model === undefined ? {} : { model }), ...(tools === undefined ? {} : { tools }) }],
  };
}

function sse(data: unknown[]) {
  return new Response(data.map(row => `data: ${typeof row === 'string' ? row : JSON.stringify(row)}\n\n`).join(''), {
    headers: { 'content-type': 'text/event-stream' },
  });
}

function completions(delta: Record<string, unknown>, finishReason: string) {
  const head = { id: 'chatcmpl_fixture', object: 'chat.completion.chunk', created: 1, model: oss.id };
  return sse([
    { ...head, choices: [{ index: 0, delta: { role: 'assistant', ...delta }, finish_reason: null }] },
    { ...head, choices: [{ index: 0, delta: {}, finish_reason: finishReason }] },
    { ...head, choices: [], usage: { prompt_tokens: 15, completion_tokens: 3, total_tokens: 18 } },
    '[DONE]',
  ]);
}

function completionsTool(id: string, name: string, args: unknown) {
  return completions({ tool_calls: [{ index: 0, id, type: 'function', function: { name, arguments: JSON.stringify(args) } }] }, 'tool_calls');
}

function codexText(text: string) {
  const item = { id: 'msg_fixture', type: 'message', role: 'assistant', status: 'in_progress', content: [] };
  const completed = { ...item, status: 'completed', content: [{ type: 'output_text', text, annotations: [] }] };
  return sse([
    { type: 'response.created', response: { id: 'resp_fixture', status: 'in_progress' } },
    { type: 'response.output_item.added', output_index: 0, item },
    { type: 'response.output_text.delta', item_id: item.id, output_index: 0, content_index: 0, delta: text },
    { type: 'response.output_item.done', output_index: 0, item: completed },
    { type: 'response.completed', response: { id: 'resp_fixture', model: sol.id, status: 'completed', output: [completed],
      usage: { input_tokens: 15, output_tokens: 3, total_tokens: 18 } } },
  ]);
}

async function smoke(python: string) {
  const cwd = process.cwd();
  const profile = join(cwd, 'agent');
  require(process.env.PI_CODING_AGENT_DIR === profile && process.env.HOME === cwd,
    'fixture must have a disposable working directory and identity');
  require(isAbsolute(python), 'fixture requires an absolute Python interpreter');
  const work = join(cwd, '.workdir');
  await mkdir(work, { mode: 0o700 });
  const desk = <T>(command: 'prepare' | 'reoffer' | 'state'): T => JSON.parse(execFileSync(python,
    ['-I', '-B', deskHelper, command], { cwd, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], timeout: 5_000 }));
  const { stale, other } = desk<{ stale: Grant; other: Grant }>('prepare');
  const toolName = (grant: Grant) => leadPrefix + createHash('sha256').update(grant.run).digest('hex').slice(0, 16);
  const staleTool = toolName(stale);

  // Fail closed before importing the SDK. Only the two request-local fetch
  // interceptors below may answer; neither has a forwarding path.
  const violations: string[] = [];
  function forbid(message: string): never {
    violations.push(message);
    throw new Error(message);
  }
  globalThis.fetch = (async (input, init) => {
    const request = new Request(input, init);
    if (request.method === 'GET' && request.url === 'https://registry.npmjs.org/@openai/codex/latest') {
      return Response.json({ version: '0.134.0' });
    }
    return forbid(`unhandled SDK fetch: ${request.method} ${request.url}`);
  }) as typeof fetch;
  globalThis.WebSocket = new Proxy(WebSocket, { construct: () => forbid('unexpected SDK WebSocket') });
  const from = (name: string) => import(Bun.resolveSync(name, sdk));
  const [{ createAgentSession, Settings }, { ModelRegistry }, { SessionManager },
    { AuthStorage }, { streamOpenAICodexResponses }, { AgentLifecycleManager }] = await Promise.all([
    from(agent) as Promise<typeof CodingSdk>,
    from(`${agent}/config/model-registry`) as Promise<typeof ModelRegistrySdk>,
    from(`${agent}/session/session-manager`) as Promise<typeof SessionSdk>,
    from(ai) as Promise<typeof AiSdk>,
    from(`${ai}/providers/openai-codex-responses`) as Promise<typeof CodexResponsesSdk>,
    from(`${agent}/registry/agent-lifecycle`) as Promise<typeof LifecycleSdk>,
  ]);
  await mkdir(profile, { recursive: true, mode: 0o700 });
  const settings = Settings.isolated({
    modelRoles: { default: solSelector, task: solSelector },
    'models.offline': true, 'models.noJudge': true, 'models.noSpotlight': true,
    'task.batch': true, 'task.maxRecursionDepth': 2, 'task.workerThreads': 0,
    'task.enableLsp': false, 'task.softRequestBudgetNotice': false,
    'task.perCallModel': 'on', 'task.perCallModelAllow': [solIdentity], 'task.maxEffort': 'high',
    'async.enabled': true, 'launch.enabled': false, 'compaction.enabled': false,
    'providers.cacheWarming': 'off',
    'retry.fallbackChains': { default: [solSelector], [ossSelector]: [solSelector] },
    'eval.py': true, 'eval.js': false, 'eval.tools.enabled': true, 'eval.autoProvision': false,
    'eval.autoBackground.enabled': false, 'python.kernelMode': 'session', 'python.interpreter': python,
    'retry.maxRetries': 1, 'retry.baseDelayMs': 1,
  });
  const auth = await AuthStorage.create(join(profile, 'agent.db'));
  const models = new ModelRegistry(auth, undefined, { settings });
  const metadata: Omit<NonNullable<ModelRegistrySdk.ProviderConfigInput['models']>[number], 'id' | 'name'> = {
    reasoning: true, thinking: { mode: 'effort', efforts: ['low', 'medium', 'high'] },
    input: ['text'], supportsTools: true, contextWindow: 131_072, maxTokens: 16_384,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
  const seen = { root: 0, leaf: 0, stale: 0, unavailable: 0, control: 0 };
  let phase: 'tree' | 'stale' | 'wrong' | 'unavailable' | 'control' = 'wrong';
  let active: Grant;
  let activeTool: string;
  let rootSawChild = false;
  let rootWaited = false;
  let rootFinished = false;
  async function readWire(input: Parameters<FetchImpl>[0], init: Parameters<FetchImpl>[1], url: string, key: string) {
    const request = new Request(input, init);
    if (request.method !== 'POST' || request.url !== url || request.headers.get('authorization') !== `Bearer ${key}`) {
      forbid(`unexpected SDK request: ${request.method} ${request.url}`);
    }
    return await request.json();
  }
  function completionResult(wire: { messages: { role: string; tool_call_id?: string; content?: string }[] }, callId: string) {
    const result = wire.messages.find(message => message.role === 'tool' && message.tool_call_id === callId);
    require(typeof result?.content === 'string', 'native finish tool returned no wire result');
    return JSON.parse(result.content);
  }
  const interceptOss: FetchImpl = async (input, init) => {
    const wire = await readWire(input, init, `${oss.baseUrl}/chat/completions`, ossKey);
    if (wire.model !== oss.id || wire.reasoning_effort !== 'high' || wire.stream !== true || wire.fallbacks?.length) {
      forbid('Cerebras request did not use exact GPT-OSS 120B High without fallbacks');
    }
    const assignment = JSON.stringify(wire.messages.filter((message: { role: string }) => message.role === 'user'));
    const available = new Set<string>(wire.tools?.map((tool: { function: { name: string } }) => tool.function.name));
    const leadTools = [...available].filter(name => name.startsWith(leadPrefix));
    if (phase === 'stale' && assignment.includes(prompts.stale)) {
      if (!isDeepStrictEqual(leadTools, [staleTool])) forbid('stale root did not receive exactly its own Eval tool');
      if (++seen.stale === 1) return completionsTool(staleFinishCall, staleTool, finishArgs);
      if (seen.stale !== 2 || completionResult(wire, staleFinishCall).error !== 'completion lease is not live and dispatched') {
        forbid('stale generation closure did not reject finish for the reoffered gap');
      }
      return completions({ content: outputs.stale }, 'stop');
    }
    if (phase === 'unavailable' && assignment.includes(prompts.unavailable)) {
      if (leadTools.length) forbid('unscoped unavailable worker received a completion tool');
      ++seen.unavailable;
      return Response.json({ error: { message: unavailableMessage, type: 'invalid_request_error', code: 'model_not_found' } }, { status: 404 });
    }
    if (phase !== 'tree') forbid(`unexpected pinned dispatch during ${phase}`);
    if (assignment.includes(prompts.leaf)) {
      if (leadTools.length) forbid('pinned descendant received a root completion tool');
      if (++seen.leaf !== 1) forbid('unexpected repeated leaf request');
      return completions({ content: outputs.leaf }, 'stop');
    }
    if (!assignment.includes(prompts.root)) forbid('pinned dispatch lacked the fixture assignment');
    if (!isDeepStrictEqual(leadTools, [activeTool])) forbid('pinned root did not receive exactly its authorized Eval tool');
    if (++seen.root === 1) {
      if (!available.has('task')) forbid('pinned root did not advertise the native task tool');
      return completionsTool('call_fixture_child', 'task', taskParams('PinLeaf', prompts.leaf));
    }
    const delivered = wire.messages.filter((message: { role: string }) => message.role !== 'assistant');
    if (rootFinished) {
      const status = completionResult(wire, finishCall);
      if (status.gap !== active.gap || status.phase !== 'release' || status.revision !== 0 ||
          status.reason !== finishReason || status.release !== 'queued' || status.stale !== false) {
        forbid('native completion tool did not report the expected exact lease closeout');
      }
      return completions({ content: outputs.root }, 'stop');
    }
    if (JSON.stringify(delivered).includes(outputs.leaf)) {
      rootSawChild = true;
      rootFinished = true;
      return completionsTool(finishCall, activeTool, finishArgs);
    }
    if (rootWaited || !available.has('wait')) forbid('native child result did not reach the pinned root');
    rootWaited = true;
    return completionsTool('call_fixture_wait', 'wait', {});
  };
  let mainProviderSession: string | undefined;
  const interceptSol = async (input: Parameters<FetchImpl>[0], init: Parameters<FetchImpl>[1], requestingSession?: string) => {
    const wire = await readWire(input, init, `${sol.baseUrl}/codex/responses`, solKey);
    // Native async result delivery can wake the actual parent Main. This is
    // distinct from a fallback request by a pinned task or its descendants.
    if (requestingSession && requestingSession === mainProviderSession) return codexText('fixture Main acknowledged');
    const text = JSON.stringify(wire.input);
    if (phase !== 'control' || wire.model !== sol.id || wire.stream !== true ||
        [prompts.root, prompts.leaf, prompts.stale, prompts.unavailable].some(prompt => text.includes(prompt)) ||
        wire.tools?.some((tool: { name?: string }) => tool.name?.startsWith(leadPrefix))) {
      forbid(`unexpected Sol dispatch in ${phase}; request was not from the verified Main session`);
    }
    if (text.includes(prompts.control) && wire.reasoning?.effort === 'high') ++seen.control;
    return codexText(outputs.control);
  };
  function assertRoute(model: Model<Api>, route: typeof oss | typeof sol, apiKey: string | undefined, expectedKey: string) {
    if (model.provider !== route.provider || model.id !== route.id || model.api !== route.api || model.baseUrl !== route.baseUrl ||
        model.transport === 'pi-native' || apiKey !== expectedKey) {
      forbid(`unexpected dispatch identity/auth: ${model.provider}/${model.id} (${model.api})`);
    }
  }

  try {
    models.registerProvider(oss.provider, { api: oss.api, baseUrl: oss.baseUrl, apiKey: ossKey,
      models: [{ ...metadata, id: oss.id, name: oss.id }],
      stream() { return forbid('pinned worker bypassed its host-scoped transport'); },
    });
    models.registerProvider(sol.provider, { api: sol.api, baseUrl: sol.baseUrl, apiKey: solKey,
      models: [{ ...metadata, id: sol.id, name: sol.id, preferWebsockets: false }],
      stream(model, context, options) {
        assertRoute(model, sol, options.apiKey, solKey);
        return streamOpenAICodexResponses(model as Model<typeof sol.api>, context, {
          ...options, fetch: (input, init) => interceptSol(input, init, options.sessionId), preferWebsockets: false,
        });
      },
    });
    const ossModel = models.find(oss.provider, oss.id);
    const solModel = models.find(sol.provider, sol.id);
    require(ossModel && solModel, 'synthetic catalog is missing the exact SDK models');
    const { session } = await createAgentSession({
      cwd, agentDir: profile, settings, authStorage: auth, modelRegistry: models,
      sessionManager: SessionManager.inMemory(cwd), model: solModel, thinkingLevel: 'high',
      enableMCP: false, disableExtensionDiscovery: true, noContextFiles: true,
      cacheWarming: 'off', toolNames: ['eval', 'task'],
    });
    mainProviderSession = session.sessionId;
    let stopObserving: (() => void) | undefined;
    try {
      const task = session.getToolForEvalBridge('task') as unknown as PinnedTaskTool | undefined;
      const evaluate = session.getToolForEvalBridge('eval');
      const jobs = session.asyncJobManager;
      const mainId = session.getAgentId();
      require(task && typeof task.executePinned === 'function' && evaluate && jobs && mainId === 'Main',
        'missing patched native task, real Eval, or disposable Main job manager');
      const manager = jobs;
      // Keep actual manager records even if a child session evicts its settled jobs on teardown.
      const observed = new Map<string, AsyncJob>();
      stopObserving = manager.onJobsChanged(() => {
        for (const job of manager.getAllJobs()) observed.set(job.id, job);
      });
      const signal = AbortSignal.timeout(30_000);
      const keyPath = join(cwd, 'synthetic-cerebras.key');
      await writeFile(keyPath, ossKey + '\n', { mode: 0o600 });
      const paid = await loadNativeOssPin(session, sdk, keyPath,
        () => forbid('transient unavailable test tripped the paid-limit latch'), interceptOss as typeof fetch);
      const pin = { ...paid, signal: AbortSignal.any([paid.signal, signal]) };
      const call = (name: string) => `native-oss-fixture-${name}-${crypto.randomUUID()}`;
      const runEval = async (code: string) => {
        const result = await evaluate.execute(call('eval'), { language: 'py', code, timeout: 10 }, signal) as TaskReceipt;
        const text = result.content.map(part => part.text ?? '').join('\n');
        require(!result.isError && !result.details?.async, `native Python Eval did not complete: ${text}`);
        return text;
      };
      const mount = async (grant: Grant, expected: string) => {
        const text = await runEval(`print("FIXTURE_SCOPE=" + mount_lead(${JSON.stringify(grant.run)}, work=Path(${JSON.stringify(work)})))`);
        const markers = text.split('\n').filter(line => line.startsWith('FIXTURE_SCOPE='));
        require(isDeepStrictEqual(markers, [`FIXTURE_SCOPE=${expected}`]), `native Eval failed to mount exactly ${expected}`);
      };
      const expectRejected = async (label: string, params: unknown, grant: typeof pin & { rootEvalTool?: string }, pattern: RegExp) => {
        let rejection: string | undefined;
        try {
          const result = await task.executePinned(call(label), params, grant, signal);
          if (result.isError && !result.details?.async) rejection = result.content.map(part => part.text ?? '').join('\n');
        } catch (error) {
          rejection = error instanceof Error ? error.message : String(error);
        }
        require(rejection && pattern.test(rejection), `${label} did not reject before dispatch: ${rejection ?? 'accepted'}`);
        onlyJobs(0);
      };
      const expectJournal = (expected: Journal, label: string) => {
        const actual = desk<Journal>('state');
        require(isDeepStrictEqual(actual, expected), `${label} changed the wrong lease or release queue: ${JSON.stringify(actual)}`);
      };
      async function settle(ack: TaskReceipt, label: string): Promise<AsyncJob> {
        const asyncReceipt = ack.details?.async;
        require(!ack.isError && asyncReceipt?.type === 'task' && ack.details?.progress?.length === 1,
          `${label} returned no single native async task receipt: ${JSON.stringify(ack)}`);
        const job = manager.getJob(asyncReceipt.jobId);
        require(job?.type === 'task' && job.ownerId === mainId && job.agentId === ack.details.progress[0].id,
          `${label} receipt does not identify a real job owned by Main`);
        await job.promise;
        return job;
      }
      function completed(job: AsyncJob, output: string) {
        require(job.status === 'completed' && job.resultText?.includes(output),
          `${job.id} had no native completion: ${job.status} ${job.errorText ?? job.resultText ?? ''}`);
      }
      function onlyJobs(count: number) {
        require(observed.size === count, `expected exactly ${count} native jobs in Main's manager, saw ${observed.size}`);
        require(violations.length === 0, violations.join('\n'));
      }

      await runEval(`import sys\nfrom pathlib import Path\nsys.dont_write_bytecode = True\nsys.path.insert(0, ${JSON.stringify(source)})`);
      const leadFile = join(source, 'lead_tools.py').replaceAll("'", "'\\''");
      await runEval(`%load '${leadFile}'`);
      await mount(stale, staleTool);
      active = desk<Grant>('reoffer');
      activeTool = toolName(active);
      require(active.gap === stale.gap && active.lease !== stale.lease && activeTool !== staleTool,
        'fixture did not prepare a distinct generation of the same gap');
      await mount(active, activeTool);
      const untouched: Journal['leads'] = [
        [stale.lease, 'gone', 'working', null, null],
        [other.lease, null, 'working', null, null],
      ];
      const before: Journal = { queue: [], leads: [...untouched, [active.lease, null, 'working', null, null]] };
      expectJournal(before, 'grant setup');

      const rootParams = taskParams('PinRoot', prompts.root, undefined, [activeTool]);
      const scoped = { ...pin, rootEvalTool: activeTool };
      const toolError = /eval|tool|grant|authoriz/i;
      await expectRejected('unscoped', rootParams, { ...pin }, toolError);
      await expectRejected('missing-scope-tool', taskParams('PinRoot', prompts.root), { ...scoped }, toolError);
      await expectRejected('wrong-scope-tool', taskParams('PinRoot', prompts.root, undefined, [staleTool]), { ...scoped }, toolError);
      await expectRejected('extra-scope-tool', taskParams('PinRoot', prompts.root, undefined, [activeTool, staleTool]), { ...scoped }, toolError);
      await expectRejected('batch-level-tool', { ...rootParams, tools: [staleTool] }, { ...scoped }, toolError);
      const absent = toolName(other);
      // The other grant has no registration in the retained Python kernel.
      await expectRejected('unmounted-scope-tool', taskParams('PinRoot', prompts.root, undefined, [absent]),
        { ...pin, rootEvalTool: absent }, toolError);
      await expectRejected('user-root-authority', { ...rootParams, rootEvalTool: activeTool }, { ...scoped }, /rootEvalTool/i);
      await expectRejected('user-item-authority', { ...rootParams, tasks: [{ ...rootParams.tasks[0], rootEvalTool: activeTool }] },
        { ...scoped }, /rootEvalTool/i);
      await expectRejected('wrong-model', taskParams('PinWrong', prompts.root, solSelector), { ...pin }, /model|selector/i);

      phase = 'stale';
      const staleRoot = await settle(await task.executePinned(call('stale'),
        taskParams('PinStale', prompts.stale, undefined, [staleTool]), { ...pin, rootEvalTool: staleTool }, signal), 'stale pinned root');
      completed(staleRoot, outputs.stale);
      require(seen.stale === 2, 'stale finish did not run exactly once');
      expectJournal(before, 'stale finish');
      onlyJobs(1);

      phase = 'tree';
      const root = await settle(await task.executePinned(call('tree'), rootParams, scoped, signal), 'pinned root');
      completed(root, outputs.root);
      const leaf = [...observed.values()].find(job => job.ownerId === root.agentId);
      require(leaf?.type === 'task' && leaf.agentId && leaf.agentId !== root.agentId, 'nested task has no real job under the pinned root');
      await leaf.promise;
      completed(leaf, outputs.leaf);
      require(seen.root === (rootWaited ? 4 : 3) && seen.leaf === 1 && rootSawChild && rootFinished,
        'missing or repeated exact root/leaf wire traffic, child delivery, or scoped completion');
      const after: Journal = { queue: [[active.lease, finishReason, null]],
        leads: [...untouched, [active.lease, null, 'release', finishReason, finishEvidence]] };
      expectJournal(after, 'scoped finish');
      onlyJobs(3);

      phase = 'unavailable';
      const unavailable = await settle(await task.executePinned(call('unavailable'), taskParams('PinUnavailable', prompts.unavailable), { ...pin }, signal), 'unavailable pinned route');
      require(seen.unavailable > 0 && unavailable.status === 'failed',
        `exact-route failure did not fail its native job: ${unavailable.status} ${unavailable.errorText ?? ''}`);
      onlyJobs(4);

      phase = 'control';
      const normal = await settle(await task.execute(call('ordinary'), taskParams('SolControl', prompts.control), signal), 'ordinary control');
      completed(normal, outputs.control);
      require(seen.control >= 1 && session.model?.provider === sol.provider && session.model.id === sol.id,
        'ordinary task did not stay on Main’s Sol route');
      onlyJobs(5);
      expectJournal(after, 'route controls');
    } finally {
      stopObserving?.();
      session.asyncJobManager?.cancelAll();
      try { await AgentLifecycleManager.global().dispose(); } finally { await session.dispose(); }
    }
  } finally {
    auth.close();
  }
}

if (process.argv[2] === '--fixture-child') {
  const python = process.argv[3];
  require(process.argv.length === 4 && python && isAbsolute(python), 'invalid native fixture child invocation');
  await smoke(python);
  process.exit(0);
} else {
  require(process.argv.length === 2, 'usage: bun ops/native-oss-sdk.fixture.ts');
  const python = process.env.PNP_FIXTURE_PYTHON ?? Bun.which('python3');
  require(python && isAbsolute(python), 'set PNP_FIXTURE_PYTHON to an absolute Python interpreter');
  const dir = await mkdtemp(join(await realpath(tmpdir()), 'native-oss-sdk-fixture-'));
  try {
    const child = Bun.spawn([process.execPath, import.meta.path, '--fixture-child', python], {
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: join(dir, 'config'), XDG_DATA_HOME: join(dir, 'data'),
        XDG_CACHE_HOME: join(dir, 'cache'), PI_CODING_AGENT_DIR: join(dir, 'agent'),
        BUN_BE_BUN: '1', PI_REQUEST_COMPRESSION: '0', PATH: `${dirname(python)}:/usr/bin:/bin`, TERM: 'dumb' },
      stdin: 'ignore', stdout: 'inherit', stderr: 'inherit', signal: AbortSignal.timeout(45_000),
    });
    const status = await child.exited;
    require(status === 0, `native OSS SDK smoke failed (exit ${status}, signal ${child.signalCode ?? 'none'})`);
    console.log('Native OSS SDK smoke passed: pinned tree, exact scoped closeout, fail-closed route, ordinary Sol task.');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}
