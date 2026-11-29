import { randomUUID } from 'node:crypto';
import { join } from 'node:path';

interface WorkerBinding { gap: string; run: string; ref: string }
interface WorkerTaskOptions { model?: string; frontier?: boolean }
interface NativeTask {
  execute(id: string, params: Record<string, unknown>, signal?: AbortSignal): Promise<unknown>;
}

export function shellWord(value: string): string {
  return `'${value.replaceAll("'", "'\"'\"'")}'`;
}

export function workerTaskParameters(binding: WorkerBinding, root: string, scope: string,
    notes: readonly string[], guidance: string, options?: WorkerTaskOptions) {
  const { gap, run, ref } = binding;
  const tree = join(run, 'tree');
  const task = [
    `Own the exact prepared assignment for ${gap}. Read ${JSON.stringify(join(run, 'brief.md'))} for the posted statement, mode, assumptions, authorized bounds or shard, and pinned examples. Accepted pin: ${ref}.`,
    `Use ${JSON.stringify(tree)} as the proof tree and ${JSON.stringify(join(run, 'scratch'))} as private writable scratch. For diagnostic builds use \`PNP_TREE=${shellWord(tree)} bash ${shellWord(join(root, 'proof.sh'))} build MODULE\`; this is not submission verification. For sparse checkout examples use local Git at the exact pin.`,
    `You are the sole writer of ${JSON.stringify(join(run, 'work.md'))}. Record your actual native job ID, decisions, material checks, and exact evidence; distinguish bounded computations from Lean-checked results.`,
    ...(notes.length ? [
      `Retained work for this exact gap: ${notes.map(path => JSON.stringify(path)).join(', ')}. Compare the exact statement, mode and hypotheses before reusing evidence. Preserve the first failed premise and exact replay bounds; do not repeat an excluded search or retry a near-witness unchanged.`,
    ] : []),
    `Use ${scope} yourself: status takes no additional arguments; for ordinary one-file proofs submit takes a scratch .lean basename and SHA-256 of the exact candidate bytes; finish takes the honest desk reason and short evidence. Coordinate with Main for results outside this tool's supported modes. Repair the same target on repair; stale means stop and preserve evidence. Queued work is not a confirmed result. Do not pass this tool to specialists or access desk credentials or receipts.`,
    guidance,
    ...(options?.frontier ? ['Use the optional local frontier_lookup at the accepted pin when applicable; a miss does not establish absence. Pass relevant evidence, not the tool, to specialists.'] : []),
  ].join('\n\n');
  return {
    context: 'Own this exact prepared P vs NP proof; the prepared brief defines the target.',
    tasks: [{
      name: `Proof${gap.split('-').at(-1)?.slice(0, 8)}x${scope.slice(-12)}`,
      agent: 'task',
      solutionSpace: 'The exact conclusion, bounds and allowed proof modes are fixed by the brief. The lead chooses the method.',
      tools: options?.frontier ? [scope, 'frontier_lookup'] : [scope],
      task,
      ...(options?.model !== undefined ? { model: options.model } : {}),
    }],
  };
}

export function invokeNativeWorker(task: NativeTask, params: Record<string, unknown>, signal?: AbortSignal): Promise<unknown> {
  return task.execute(`pnp-native-task-${randomUUID()}`, params, signal);
}
