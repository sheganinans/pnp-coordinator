import { closeSync, fsyncSync, lstatSync, openSync, writeFileSync } from 'node:fs';
import { mkdir, readFile, realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { cerebrasEndpoint, workerCerebrasFetch } from './offline-cerebras-route';
import { nativeDiagnosticSession, writeNativeDiagnostics } from './offline-native-diagnostics';
import { invokeNativeWorker, workerTaskParameters } from './native-worker-task';

const root = '/run';
const controls = '/offline-controls';
const sdk = '/offline-sdk';
const agent = '@oh-my-pi/pi-coding-agent';
const provider = 'cerebras';
const id = 'gpt-oss-120b';
const api = 'openai-completions';
const modelId = `${provider}/${id}`;
const selector = `${modelId}:high`;
const baseUrl = 'https://api.cerebras.ai/v1';
const marker = 'offline-calibration-local-marker';
const socket = '/inference.sock';
const hex = /^[0-9a-f]{64}$/;

function require(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

function durableClock(firstInputMs: number) {
  const file = openSync(join(root, '.workdir/first-input.json'), 'wx', 0o600);
  try {
    writeFileSync(file, JSON.stringify({ first_input_ms: firstInputMs }) + '\n');
    fsyncSync(file);
  } finally {
    closeSync(file);
  }
  const dir = openSync(join(root, '.workdir'), 'r');
  try { fsyncSync(dir); } finally { closeSync(dir); }
}

async function run() {
  const [, , capsule, capsuleSha, preludeManifestSha] = process.argv;
  require(process.argv.length === 5 && capsule === `${root}/capsule.json` && hex.test(capsuleSha) && hex.test(preludeManifestSha),
    'expected /run/capsule.json and exact capsule and prelude manifest SHA-256s');
  require(process.cwd() === root && process.env.HOME === `${root}/home` && import.meta.dir === controls &&
    process.env.GIT_ALLOW_PROTOCOL === '' && !process.env.LEAN_PATH && !process.env.PYTHONPATH,
    'expected a fresh isolated run directory, home, and path configuration');
  require(lstatSync(socket).isSocket(), 'missing mounted inference socket');
  const lean = Bun.which('lean');
  const python = Bun.which('python3');
  require(lean && python, 'missing pinned Lean or Python executable');
  const helper = (command: string, ...args: string[]) => {
    const result = Bun.spawnSync([python, '-B', join(controls, 'offline-calibration-worker.py'), command, ...args]);
    require(result.exitCode === 0, `local ${command} failed: ${result.stderr.toString().trim()}`);
    return JSON.parse(result.stdout.toString());
  };
  const binding = helper('prepare', capsuleSha, preludeManifestSha, await realpath(lean));
  process.env.LEAN_PATH = join(root, 'prelude');
  process.env.PYTHONDONTWRITEBYTECODE = '1';
  const policy = JSON.parse(await readFile(join(controls, 'native-proof-policy.json'), 'utf8'));
  const profile = join(root, 'home/sdk-agent');
  await mkdir(profile, { recursive: true, mode: 0o700 });

  const from = (name: string) => import(Bun.resolveSync(name, sdk));
  const [{ createAgentSession, discoverAuthStorage, Settings }, { ModelRegistry }, { SessionManager },
    { streamOpenAICompletions }, { AgentLifecycleManager }] = await Promise.all([
    from(agent), from(`${agent}/config/model-registry`), from(`${agent}/session/session-manager`),
    from('@oh-my-pi/pi-ai/providers/openai-completions'), from(`${agent}/registry/agent-lifecycle`),
  ]);
  const settings = Settings.isolated({
    'task.maxRecursionDepth': 2, 'task.enableLsp': true, 'models.offline': true,
    'task.softRequestBudgetNotice': false, 'task.agentSoftRequestBudget': { task: 400 },
    'models.noJudge': true, 'models.noSpotlight': true, 'eval.tools.enabled': true,
    'task.perCallModel': 'on', 'task.perCallModelAllow': [modelId], 'task.maxEffort': 'high',
    // Wait on the actual native result, not an acknowledgement for an async job.
    'async.enabled': false,
  });
  const auth = await discoverAuthStorage(profile, { settings });
  const models = new ModelRegistry(auth);
  const unixFetch = workerCerebrasFetch(socket);
  let scope = '';
  let firstInputMs = 0;
  let attempted = 0;
  let requestBytes = 0;
  const stop = new AbortController();
  let terminal: { outcome: 'submitted_unchecked' | 'finished_without_candidate' | 'no_candidate'; frozen_at_ms: number } | null = null;
  const assertModel = (model: { provider: string; id: string; api: string; baseUrl: string; transport?: string }) => {
    require(model.provider === provider && model.id === id && model.api === api && model.baseUrl === baseUrl &&
      model.transport !== 'pi-native', 'non-designated dispatch model');
  };
  function stopAtTerminal(noCandidateReason = '') {
    if (!terminal && firstInputMs) {
      terminal = helper('freeze', String(attempted), String(requestBytes), noCandidateReason);
      if (terminal) stop.abort();
    }
  }
  function guardTerminal() {
    stopAtTerminal();
    stop.signal.throwIfAborted();
  }
  const guardedFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    guardTerminal();
    const request = new Request(input, init);
    require(request.url === cerebrasEndpoint && request.method === 'POST', 'unexpected stock completions endpoint');
    const body = await request.clone().arrayBuffer();
    const wire = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body));
    require(wire.model === id && wire.reasoning_effort === 'high' && wire.stream === true,
      'incorrect completions wire model or effort');
    guardTerminal(); // Close the race with another native tool finishing during body inspection.
    if (!firstInputMs) {
      require(JSON.stringify(wire.messages).includes(binding.gap), 'first request is not task-bearing');
      require(JSON.stringify(wire.messages).includes(binding.module), 'first request is missing the exact proof module');
      require(wire.tools?.some((tool: { function?: { name?: string } }) => tool.function?.name === scope),
        'missing exact scoped completion tool in the first Worker request');
      firstInputMs = Date.now();
      durableClock(firstInputMs);
    }
    ++attempted;
    requestBytes += body.byteLength;
    return unixFetch(request);
  }) as typeof fetch;

  // Keep the stock catalog entry, API option mapping, completions formatter,
  // and SSE parser. The provider hook changes only the allowed route and transport.
  models.registerProvider(provider, {
    apiKey: marker,
    stream(model: Parameters<typeof assertModel>[0], context: { tools?: { name: string }[] }, options: Record<string, unknown>) {
      assertModel(model);
      require(scope, 'native Worker scope has not been established');
      require(options.apiKey === marker, 'unexpected Worker authentication configuration');
      return streamOpenAICompletions(model, context, {
        ...options, apiKey: marker, fallbacks: undefined, fetch: guardedFetch,
      });
    },
  });
  const model = models.find(provider, id);
  require(model, 'stock catalog is missing the exact Cerebras model');
  assertModel(model);
  const manager = await nativeDiagnosticSession(SessionManager, root);
  let taskResult: unknown;
  let childId: string | undefined;
  const readTerminal = () => terminal;
  let stopReason: 'submitted_unchecked' | 'finished_without_candidate' | 'no_candidate' |
    'native_cancelled' | 'native_failure' | 'setup_failure' = 'setup_failure';
  const { session } = await createAgentSession({
    cwd: root, agentDir: profile, settings, model, authStorage: auth, modelRegistry: models,
    sessionManager: manager, enableMCP: false, disableExtensionDiscovery: true,
    noContextFiles: true, skipPythonPreflight: true, cacheWarming: 'off', disableModelFallback: true,
    disableServerSideFallback: true, thinkingLevel: 'high', toolNames: ['task', 'eval'], assertDispatchModel: assertModel,
  });
  try {
    const task = session.getToolForEvalBridge('task');
    const ev = session.getToolForEvalBridge('eval');
    require(task && ev, 'native task or Python eval unavailable');
    const pythonEval = async (code: string) => {
      const result = await ev.execute(crypto.randomUUID(), { language: 'py', code }, undefined);
      require(!result.isError, 'native Python eval failed');
      return result.content?.map((row: { text?: string }) => row.text ?? '').join('\n') ?? '';
    };
    await pythonEval(`import sys; sys.path.insert(0, ${JSON.stringify(controls)})`);
    await pythonEval(`%load ${join(controls, 'lead_tools.py')}`);
    const mounted = await pythonEval(`print('SCOPE=' + mount_lead(${JSON.stringify(binding.run)}, work=_LeadPath(${JSON.stringify(join(root, '.workdir'))})))`);
    scope = /SCOPE=(lead_complete_[0-9a-f]{16})/.exec(mounted)?.[1] ?? '';
    require(scope, 'Python eval failed to mount the exact completion tool');
    const params = workerTaskParameters(binding, root, scope, [],
      `${policy.guidance}\nThe exact theorem and checker target for this assignment is ${binding.module}.`, { model: selector });
    childId = params.tasks[0].name;
    stopReason = 'native_failure';
    try {
      taskResult = await invokeNativeWorker(task, params, stop.signal);
    } catch (error) {
      if (!stop.signal.aborted || !terminal) throw error;
    }
    // Some terminal tool responses are the last tool call of the session.
    stopAtTerminal();
    if (!terminal) {
      require(firstInputMs && taskResult && typeof taskResult === 'object' &&
        (!('isError' in taskResult) || taskResult.isError !== true),
        'native Worker did not settle successfully');
      stopAtTerminal('native_task_returned');
    }
    const result = readTerminal();
    require(result, 'missing native terminal receipt');
    stopReason = result.outcome;
  } finally {
    const lifecycle = AgentLifecycleManager.global();
    if (childId) await lifecycle.release(childId);
    await lifecycle.dispose();
    await session.dispose();
    const result = readTerminal();
    await writeNativeDiagnostics({ root, session: manager, taskResult, childId, firstInputMs: firstInputMs || null,
      frozenAtMs: result?.frozen_at_ms ?? null, stopReason });
  }
}

try {
  await run();
  process.exit(0);
} catch (error) {
  console.error(error instanceof Error ? error.message : 'calibration worker failed');
  process.exit(1);
}
