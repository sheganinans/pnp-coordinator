import { constants } from 'node:fs';
import { lstat, mkdir, open, realpath } from 'node:fs/promises';
import { join, relative, resolve } from 'node:path';

const diagnosticDir = '.native-diagnostics';
const mainStem = 'main';
const stopReasons = [
  'submitted_unchecked', 'finished_without_candidate', 'no_candidate',
  'native_cancelled', 'native_failure', 'setup_failure',
] as const;

interface NativeManager {
  getSessionFile(): string | undefined;
}

interface NativeManagerFactory<T extends NativeManager> {
  open(file: string, sessionDir: string, storage: undefined, options: {
    initialCwd: string; suppressBreadcrumb: true;
  }): Promise<T>;
}

type Row = Record<string, unknown>;
const record = (value: unknown): Row | undefined =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Row : undefined;
const count = (value: unknown): number | null =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;

async function privateDirectory(path: string) {
  const stat = await lstat(path);
  if (!stat.isDirectory() || stat.uid !== process.getuid?.() || (stat.mode & 0o077) !== 0 ||
      await realpath(path) !== path) throw new Error('Unsafe native diagnostics directory');
}

export async function nativeDiagnosticSession<T extends NativeManager>(SessionManager: NativeManagerFactory<T>, root: string) {
  await privateDirectory(root);
  const directory = join(root, diagnosticDir);
  const main = join(directory, `${mainStem}.jsonl`);
  await mkdir(directory, { mode: 0o700 });
  // The stock Task lease derives its artifact directory by dropping `.jsonl`.
  await mkdir(join(directory, mainStem), { mode: 0o700 });
  const manager = await SessionManager.open(main, directory, undefined, { initialCwd: root, suppressBreadcrumb: true });
  if (manager.getSessionFile() !== main) throw new Error('Unexpected native Main transcript path');
  // Opening a fresh explicit path materializes its header, even before any assistant message.
  return manager;
}

const usageFields = ['input', 'output', 'cacheRead', 'cacheWrite', 'totalTokens'] as const;
function nativeUsage(value: unknown) {
  const row = record(value);
  if (!row) return null;
  const input = count(row.input), output = count(row.output), cacheRead = count(row.cacheRead),
    cacheWrite = count(row.cacheWrite), totalTokens = count(row.totalTokens);
  if (input === null || output === null || cacheRead === null || cacheWrite === null || totalTokens === null ||
      !(input || output || cacheRead || cacheWrite || totalTokens)) return null;
  // The stock completions parser keeps an all-zero usage object if no usage arrived.
  return { input, output, cacheRead, cacheWrite, totalTokens };
}

async function inspectTranscript(file: string, root: string, parent?: string) {
  const invalid = { state: 'invalid' as const, path: null, metrics: null };
  const handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK).catch((error: NodeJS.ErrnoException) => {
    if (error.code === 'ENOENT') return null;
    if (error.code === 'ELOOP') return undefined;
    throw error;
  });
  if (handle === null) return { state: 'missing' as const, path: null, metrics: null };
  if (handle === undefined) return invalid;
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.nlink !== 1 || stat.uid !== process.getuid?.() || (stat.mode & 0o022) !== 0) return invalid;
    let header = false;
    let turns = 0, tools = 0, meteredTurns = 0;
    let lastStop: 'stop' | 'length' | 'toolUse' | 'error' | 'aborted' | null = null;
    const totals = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 };
    for await (const line of handle.readLines()) {
      if (!line) continue;
      let entry: Row | undefined;
      try { entry = record(JSON.parse(line)); } catch { return invalid; }
      if (!entry) return invalid;
      if (!header) {
        if (entry.type === 'title') continue;
        if (entry.type !== 'session' || entry.cwd !== root || entry.parentSession !== parent ||
            typeof entry.id !== 'string' || !entry.id) return invalid;
        header = true;
      }
      if (entry.type !== 'message') continue;
      const message = record(entry.message);
      if (!message) return invalid;
      if (message.role === 'toolResult') {
        const details = record(message.details);
        if (details?.__synthetic !== true && details?.__interrupted !== true) tools++;
      }
      if (message.role !== 'assistant' || typeof message.api !== 'string' ||
          typeof message.provider !== 'string' || typeof message.model !== 'string') continue;
      const stop = message.stopReason;
      if (stop === 'error' || stop === 'aborted') { lastStop = stop; continue; }
      if (stop !== 'stop' && stop !== 'length' && stop !== 'toolUse') continue;
      lastStop = stop;
      turns++;
      const usage = nativeUsage(message.usage);
      if (usage) {
        meteredTurns++;
        for (const field of usageFields) totals[field] += usage[field];
      }
    }
    if (!header) return invalid;
    return { state: 'present' as const, path: relative(root, file), metrics: {
      completed_provider_turns: turns, completed_tool_results: tools, last_assistant_stop: lastStop,
      turns_with_usage: meteredTurns, usage: meteredTurns ? totals : null,
    } };
  } finally { await handle.close(); }
}

interface NativeDiagnostics {
  root: string;
  session: NativeManager;
  childId?: string;
  taskResult?: unknown;
  firstInputMs?: number | null;
  frozenAtMs?: number | null;
  stopReason: typeof stopReasons[number];
}

/** Call only after Task settlement and native session teardown; this never talks to the provider. */
export async function writeNativeDiagnostics({root, session, childId, taskResult, firstInputMs, frozenAtMs, stopReason}: NativeDiagnostics) {
  if (resolve(root) !== root) throw new Error('Expected an absolute native diagnostics root');
  const directory = join(root, diagnosticDir), artifacts = join(directory, mainStem);
  for (const path of [root, directory, artifacts]) await privateDirectory(path);
  const main = join(directory, `${mainStem}.jsonl`);
  if (session.getSessionFile() !== main) throw new Error('Unexpected native Main transcript path');

  const result = record(taskResult), details = record(result?.details);
  // The program supplies the exact single spawn name before invoking Task. The
  // final result can omit it when cancellation wins the synchronous Task join.
  const child = childId !== undefined && Array.isArray(details?.results)
    ? record(details.results.find((row: unknown) => record(row)?.id === childId)) : undefined;
  if (childId !== undefined && !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(childId)) throw new Error('Unsafe native Task id');
  const mainTranscript = await inspectTranscript(main, root);
  const childTranscript = childId === undefined ? { state: 'unobserved', path: null, metrics: null }
    : await inspectTranscript(join(artifacts, `${childId}.jsonl`), root, main);
  const receipt = {
    version: 1,
    first_input_ms: count(firstInputMs) || null, frozen_at_ms: count(frozenAtMs) || null,
    stop_reason: stopReasons.includes(stopReason) ? stopReason : null,
    main_transcript: { state: mainTranscript.state, path: mainTranscript.path },
    child_transcript: childTranscript,
    native_task: result ? {
      is_error: result.isError === true,
      child_result: child ? {
        exit_code: count(child.exitCode), aborted: child.aborted === true, error_reported: typeof child.error === 'string',
        sdk_requests: count(child.requests), sdk_tokens: count(child.tokens), usage: nativeUsage(child.usage),
      } : null,
    } : null,
  };
  const handle = await open(join(directory, 'receipt.json'), 'wx', 0o600);
  try { await handle.writeFile(`${JSON.stringify(receipt)}\n`); await handle.sync(); }
  finally { await handle.close(); }
  const dir = await open(directory, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try { await dir.sync(); } finally { await dir.close(); }
}
