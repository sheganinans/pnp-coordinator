import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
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
  unavailable: 'PIN_FIXTURE_UNAVAILABLE_ASSIGNMENT',
  control: 'PIN_FIXTURE_SOL_ASSIGNMENT',
};
const outputs = {
  root: 'PIN_FIXTURE_ROOT_SAW_CHILD',
  leaf: 'PIN_FIXTURE_ACTUAL_CHILD_RESULT',
  control: 'PIN_FIXTURE_ORDINARY_SOL_RESULT',
};
const unavailableMessage = 'fixture exact Cerebras route is unavailable';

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
  }, abortSignal?: AbortSignal): Promise<TaskReceipt>;
}

function require(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

function taskParams(name: string, task: string, model?: string) {
  return {
    context: 'Disposable native SDK smoke; no files or commands are needed.',
    tasks: [{ name, agent: 'task', solutionSpace: 'Only return the scripted fixture result.', task,
      ...(model === undefined ? {} : { model }) }],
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

async function smoke() {
  const cwd = process.cwd();
  const profile = join(cwd, 'agent');
  require(process.env.PI_CODING_AGENT_DIR === profile && process.env.HOME === cwd,
    'fixture must have a disposable working directory and identity');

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
    'retry.maxRetries': 1, 'retry.baseDelayMs': 1,
  });
  const auth = await AuthStorage.create(join(profile, 'agent.db'));
  const models = new ModelRegistry(auth, undefined, { settings });
  const metadata: Omit<NonNullable<ModelRegistrySdk.ProviderConfigInput['models']>[number], 'id' | 'name'> = {
    reasoning: true, thinking: { mode: 'effort', efforts: ['low', 'medium', 'high'] },
    input: ['text'], supportsTools: true, contextWindow: 131_072, maxTokens: 16_384,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
  const seen = { root: 0, leaf: 0, unavailable: 0, control: 0 };
  let phase: 'tree' | 'wrong' | 'unavailable' | 'control' = 'tree';
  let rootSawChild = false;
  let rootWaited = false;
  async function readWire(input: Parameters<FetchImpl>[0], init: Parameters<FetchImpl>[1], url: string, key: string) {
    const request = new Request(input, init);
    if (request.method !== 'POST' || request.url !== url || request.headers.get('authorization') !== `Bearer ${key}`) {
      forbid(`unexpected SDK request: ${request.method} ${request.url}`);
    }
    return await request.json();
  }
  const interceptOss: FetchImpl = async (input, init) => {
    const wire = await readWire(input, init, `${oss.baseUrl}/chat/completions`, ossKey);
    if (wire.model !== oss.id || wire.reasoning_effort !== 'high' || wire.stream !== true || wire.fallbacks?.length) {
      forbid('Cerebras request did not use exact GPT-OSS 120B High without fallbacks');
    }
    const assignment = JSON.stringify(wire.messages.filter((message: { role: string }) => message.role === 'user'));
    if (phase === 'unavailable' && assignment.includes(prompts.unavailable)) {
      ++seen.unavailable;
      return Response.json({ error: { message: unavailableMessage, type: 'invalid_request_error', code: 'model_not_found' } }, { status: 404 });
    }
    if (phase !== 'tree') forbid(`unexpected pinned dispatch during ${phase}`);
    if (assignment.includes(prompts.leaf)) {
      if (++seen.leaf !== 1) forbid('unexpected repeated leaf request');
      return completions({ content: outputs.leaf }, 'stop');
    }
    if (!assignment.includes(prompts.root)) forbid('pinned dispatch lacked the fixture assignment');
    const available = new Set(wire.tools?.map((tool: { function?: { name?: string } }) => tool.function?.name));
    if (++seen.root === 1) {
      if (!available.has('task')) forbid('pinned root did not advertise the native task tool');
      return completionsTool('call_fixture_child', 'task', taskParams('PinLeaf', prompts.leaf));
    }
    const delivered = wire.messages.filter((message: { role: string }) => message.role !== 'assistant');
    if (JSON.stringify(delivered).includes(outputs.leaf)) {
      rootSawChild = true;
      return completions({ content: outputs.root }, 'stop');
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
        [prompts.root, prompts.leaf, prompts.unavailable].some(prompt => text.includes(prompt))) {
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
      enableMCP: false, disableExtensionDiscovery: true, noContextFiles: true, skipPythonPreflight: true,
      cacheWarming: 'off', toolNames: ['task'],
    });
    mainProviderSession = session.sessionId;
    let stopObserving: (() => void) | undefined;
    try {
      const task = session.getToolForEvalBridge('task') as unknown as PinnedTaskTool | undefined;
      const jobs = session.asyncJobManager;
      const mainId = session.getAgentId();
      require(task && typeof task.executePinned === 'function' && jobs && mainId === 'Main',
        'missing patched native task or disposable Main job manager');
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

      const root = await settle(await task.executePinned(call('tree'), taskParams('PinRoot', prompts.root), pin, signal), 'pinned root');
      completed(root, outputs.root);
      const leaf = [...observed.values()].find(job => job.ownerId === root.agentId);
      require(leaf?.type === 'task' && leaf.agentId && leaf.agentId !== root.agentId, 'nested task has no real job under the pinned root');
      await leaf.promise;
      completed(leaf, outputs.leaf);
      require(seen.root === (rootWaited ? 3 : 2) && seen.leaf === 1 && rootSawChild,
        'missing or repeated exact root/leaf wire traffic, or missing child result delivery');
      onlyJobs(2);

      phase = 'wrong';
      let rejection: string | undefined;
      try {
        const rejected = await task.executePinned(call('wrong'), taskParams('PinWrong', prompts.root, solSelector), { ...pin }, signal);
        if (rejected.isError) rejection = rejected.content.map(part => part.text ?? '').join('\n');
      } catch (error) {
        rejection = error instanceof Error ? error.message : String(error);
      }
      require(rejection && /model|selector/i.test(rejection), 'host pin accepted an explicit competing model selector');
      onlyJobs(2);

      phase = 'unavailable';
      const unavailable = await settle(await task.executePinned(call('unavailable'), taskParams('PinUnavailable', prompts.unavailable), { ...pin }, signal), 'unavailable pinned route');
      require(seen.unavailable > 0 && unavailable.status === 'failed',
        `exact-route failure did not fail its native job: ${unavailable.status} ${unavailable.errorText ?? ''}`);
      onlyJobs(3);

      phase = 'control';
      const normal = await settle(await task.execute(call('ordinary'), taskParams('SolControl', prompts.control), signal), 'ordinary control');
      completed(normal, outputs.control);
      require(seen.control >= 1 && session.model?.provider === sol.provider && session.model.id === sol.id,
        'ordinary task did not stay on Main’s Sol route');
      onlyJobs(4);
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
  await smoke();
  process.exit(0);
} else {
  require(process.argv.length === 2, 'usage: bun ops/native-oss-sdk.fixture.ts');
  const dir = await mkdtemp(join(tmpdir(), 'native-oss-sdk-fixture-'));
  try {
    const child = Bun.spawn([process.execPath, import.meta.path, '--fixture-child'], {
      cwd: dir,
      env: { HOME: dir, XDG_CONFIG_HOME: join(dir, 'config'), XDG_DATA_HOME: join(dir, 'data'),
        XDG_CACHE_HOME: join(dir, 'cache'), PI_CODING_AGENT_DIR: join(dir, 'agent'),
        BUN_BE_BUN: '1', PI_REQUEST_COMPRESSION: '0', PATH: '/usr/bin:/bin', TERM: 'dumb' },
      stdin: 'ignore', stdout: 'inherit', stderr: 'inherit', signal: AbortSignal.timeout(45_000),
    });
    const status = await child.exited;
    require(status === 0, `native OSS SDK smoke failed (exit ${status}, signal ${child.signalCode ?? 'none'})`);
    console.log('Native OSS SDK smoke passed: pinned root and child, fail-closed route, ordinary Sol task.');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}
