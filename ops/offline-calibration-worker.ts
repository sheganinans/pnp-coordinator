import { closeSync, fsyncSync, lstatSync, openSync, writeFileSync } from 'node:fs';
import { mkdir, readFile, realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { cerebrasEndpoint, workerCerebrasFetch } from './offline-cerebras-route';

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
const maxTokens = 4096;
const maxCalls = 6;
const maxRequestBytes = 65536;
const maxTotalBytes = 262144;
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
    { streamOpenAICompletions }, { workerTaskParameters }] = await Promise.all([
    from(agent), from(`${agent}/config/model-registry`), from(`${agent}/session/session-manager`),
    from('@oh-my-pi/pi-ai/providers/openai-completions'), import(join(controls, 'native-parity-dispatch.ts')),
  ]);
  const settings = Settings.isolated({
    'task.maxRecursionDepth': 2, 'task.enableLsp': true, 'models.offline': true,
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
  let boundaryFailure = false;
  const assertModel = (model: { provider: string; id: string; api: string; baseUrl: string; transport?: string }) => {
    require(model.provider === provider && model.id === id && model.api === api && model.baseUrl === baseUrl &&
      model.transport !== 'pi-native', 'non-designated dispatch model');
  };
  function stopAtTerminal(noCandidateReason = '') {
    if (firstInputMs && helper('freeze', String(attempted), String(requestBytes), noCandidateReason) !== null) {
      // The export has fsynced the queued source and receipt. Do not hand
      // control back to the SDK: it would be free to make another request.
      process.exit(0);
    }
  }
  const guardedFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    try {
      stopAtTerminal();
      const request = new Request(input, init);
      require(request.url === cerebrasEndpoint && request.method === 'POST', 'unexpected stock completions endpoint');
      const body = await request.clone().arrayBuffer();
      const wire = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body));
      require(wire.model === id && wire.reasoning_effort === 'high' && wire.stream === true &&
        (wire.max_tokens ?? wire.max_completion_tokens) === maxTokens, 'incorrect completions wire model, effort, or cap');
      require(wire.tools?.some((tool: { function?: { name?: string } }) => tool.function?.name === scope),
        'missing exact scoped completion tool in Worker request');
      if (body.byteLength > maxRequestBytes || requestBytes + body.byteLength > maxTotalBytes || attempted >= maxCalls) {
        if (!boundaryFailure) stopAtTerminal('inference_cap_exhausted');
        throw new Error('inference cap exhausted before a valid terminal outcome');
      }
      // Read again after yielding while inspecting the body, before any byte
      // is handed to the socket. This also gates adapter-internal retries.
      stopAtTerminal();
      if (!firstInputMs) {
        require(JSON.stringify(wire.messages).includes(binding.gap), 'first request is not task-bearing');
        firstInputMs = Date.now();
        durableClock(firstInputMs);
      }
      ++attempted;
      requestBytes += body.byteLength;
      const response = await unixFetch(request);
      if (!response.ok) boundaryFailure = true;
      return response;
    } catch (error) {
      boundaryFailure = true;
      throw error;
    }
  }) as typeof fetch;

  // Keep the stock catalog entry, API option mapping, completions formatter,
  // and SSE parser. The provider hook only replaces transport and caps.
  models.registerProvider(provider, {
    apiKey: marker,
    stream(model: Parameters<typeof assertModel>[0], context: { tools?: { name: string }[] }, options: Record<string, unknown>) {
      try {
        assertModel(model);
        require(scope && context.tools?.some(tool => tool.name === scope) && context.tools.some(tool => tool.name === 'task'),
          'not the scoped native Worker');
        require(options.apiKey === marker, 'unexpected Worker authentication configuration');
        return streamOpenAICompletions(model, context, {
          ...options, apiKey: marker, maxTokens, maxHttpAttempts: 1, fallbacks: undefined, fetch: guardedFetch,
        });
      } catch (error) {
        boundaryFailure = true;
        throw error;
      }
    },
  });
  const model = models.find(provider, id);
  require(model, 'stock catalog is missing the exact Cerebras model');
  assertModel(model);
  const { session } = await createAgentSession({
    cwd: root, agentDir: profile, settings, model, authStorage: auth, modelRegistry: models,
    sessionManager: SessionManager.inMemory(root), enableMCP: false, disableExtensionDiscovery: true,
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
    const params = workerTaskParameters(binding, root, scope, [], `${policy.guidance}
For this independent calibration, the prepared brief is the only task context. Use \`import PEqualNP.Defs\` from the sealed prelude and the pinned \`lean\` executable for local diagnostics; no proof checkout, historical materials, branch operations, or final checking are available. Work within the single native Worker.`);
    params.tasks[0].model = selector;
    const result = await task.execute(crypto.randomUUID(), params, undefined);
    // Some terminal tool responses may not be followed by a model turn.
    stopAtTerminal();
    require(firstInputMs && !boundaryFailure && !result.isError, 'native Worker or transport did not settle successfully');
    stopAtTerminal('native_task_returned');
    throw new Error('missing native terminal receipt');
  } finally {
    await Promise.race([session.dispose(), Bun.sleep(2000)]);
  }
}

try {
  await run();
  process.exit(0);
} catch (error) {
  console.error(error instanceof Error ? error.message : 'calibration worker failed');
  process.exit(1);
}
