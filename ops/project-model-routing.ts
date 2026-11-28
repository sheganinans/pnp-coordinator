import type { BeforeSubagentSpawnEvent, ExtensionAPI, ExtensionAgentIdentity } from '@oh-my-pi/pi-coding-agent';

export const PROOF_MODEL = 'openai-codex/gpt-6.2-sol';
export const PROOF_DEFAULT_EFFORT = 'high';
export const PROOF_DEFAULT_SELECTOR = `${PROOF_MODEL}:${PROOF_DEFAULT_EFFORT}`;
const FIXED_ROUTES: Record<string, string> = {
  scout: `${PROOF_MODEL}:medium`,
  sonic: `${PROOF_MODEL}:medium`,
  'frontier-analyst': PROOF_MODEL,
  'frontier-specialist': PROOF_MODEL,
};
const PROOF_EFFORTS = new Set(['low', 'medium', PROOF_DEFAULT_EFFORT]);
const PROOF_SELECTORS = new Set([...PROOF_EFFORTS].map(level => `${PROOF_MODEL}:${level}`));
const PROOF_SELECTOR_LIST = [...PROOF_SELECTORS].join(', ');
const NATIVE_PROOF_LEAD = /^Proof[a-z0-9]{1,8}x[0-9a-f]{12}(?:-\d+)?$/;

export function isProofModel(model: { provider: string; id: string } | undefined): boolean {
  return model !== undefined && `${model.provider}/${model.id}` === PROOF_MODEL;
}

export function isProofEffort(level: unknown): boolean {
  return typeof level === 'string' && PROOF_EFFORTS.has(level);
}

export function nativeProofLeadName(gap: string, scope: string): string {
  return `Proof${gap.split('-').at(-1)?.slice(0, 8)}x${scope.slice(-12)}`;
}

function isProofSelector(selector: unknown): boolean {
  return typeof selector === 'string' && PROOF_SELECTORS.has(selector);
}

function isNativeProofLead(owner: ExtensionAgentIdentity): boolean {
  return owner.kind === 'sub' && owner.name === 'task' && owner.depth === 1 && owner.parentId === 'Main' &&
    NATIVE_PROOF_LEAD.test(owner.id);
}

export function proofSpawnProblem(event: BeforeSubagentSpawnEvent, owner: ExtensionAgentIdentity): string | undefined {
  if (owner.kind === 'main' && event.agent === 'task' && event.spawnKey && NATIVE_PROOF_LEAD.test(event.spawnKey)) {
    return event.invocationKind === 'task' && event.modelRole === undefined &&
      event.patterns.length === 1 && isProofSelector(event.patterns[0]) ? undefined :
      `A native proof lead must use one exact model: ${PROOF_SELECTOR_LIST}.`;
  }
  if (!isNativeProofLead(owner)) return;
  // Leave fixed roles on native configured selection; do not promote them to proof defaults.
  const fixed = Object.hasOwn(FIXED_ROUTES, event.agent) ? FIXED_ROUTES[event.agent] : undefined;
  if (fixed) {
    return event.modelRole === undefined && event.patterns.length === 1 && event.patterns[0] === fixed
      ? undefined : `${event.agent} uses its fixed native route ${fixed}; omit model.`;
  }
  if (event.modelRole === undefined && event.patterns.length === 1 && isProofSelector(event.patterns[0])) return;
  return `A proof specialist must use one exact model: ${PROOF_SELECTOR_LIST}.`;
}

export function proofTaskProblem(input: Record<string, unknown>, owner: ExtensionAgentIdentity): string | undefined {
  if (!isNativeProofLead(owner)) return;
  for (const raw of Array.isArray(input.tasks) ? input.tasks : [input]) {
    if (!raw || typeof raw !== 'object') continue; // Native schema owns other task validation.
    const { agent, model, effort } = raw as Record<string, unknown>;
    if (effort !== undefined) return 'Use an exact model suffix, not task effort.';
    if (typeof agent === 'string' && Object.hasOwn(FIXED_ROUTES, agent.trim())) {
      if (model !== undefined) return `${agent} uses its fixed native role; omit model.`;
    } else if (!isProofSelector(model)) {
      return `Supply one exact proof specialist model: ${PROOF_SELECTOR_LIST}.`;
    }
  }
}

/** Loaded as a file so native worker threads and revived leads can bind it. */
export default function projectModelRouting(pi: ExtensionAPI): void {
  pi.on('before_subagent_spawn', (event, { agent }) => {
    const reason = proofSpawnProblem(event, agent);
    if (reason) return { block: true, reason };
  });
  let taskBound = false;
  pi.on('session_start', (_event, { agent }) => {
    if (taskBound || !isNativeProofLead(agent)) return;
    taskBound = true;
    pi.on('tool_call', (event, { agent: owner }) => {
      if (event.toolName !== 'task') return;
      const reason = proofTaskProblem(event.input as Record<string, unknown>, owner);
      if (reason) return { block: true, reason };
    });
  });
}
