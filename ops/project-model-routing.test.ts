import { expect, test } from 'bun:test';
import type { BeforeSubagentSpawnEvent, ExtensionAgentIdentity } from '@oh-my-pi/pi-coding-agent';
import {
  isProofEffort, isProofModel, nativeProofLeadName, proofSpawnProblem, proofTaskProblem, PROOF_DEFAULT_SELECTOR,
} from './project-model-routing';

const MAIN: ExtensionAgentIdentity = { kind: 'main', id: 'Main', name: 'main', depth: 0 };
const LEAD: ExtensionAgentIdentity = { kind: 'sub', id: 'Proof169x0123456789ab-2', name: 'task', depth: 1, parentId: 'Main' };
const HIGH = 'openai-codex/gpt-6.2-sol:high';
const MEDIUM = 'openai-codex/gpt-6.2-sol:medium';
const LOW = 'openai-codex/gpt-6.2-sol:low';
const BARE = 'openai-codex/gpt-6.2-sol';
const DISALLOWED = [BARE, `${BARE}:xhigh`, `${BARE}:max`, `${BARE}:auto`, `${BARE}:inherit`, `${BARE}:off`,
  'gpt-6.2-sol:high', 'openai-codex/gpt-6.2-*:high', 'OpenAI-Codex/gpt-6.2-sol:high',
  'openai-codex/gpt-6-luna:high', 'openai-codex/gpt-5.6-luna:low', '@task:high',
  `${BARE}@custom:high`, `${HIGH},${LOW}`];
const nativeLead: BeforeSubagentSpawnEvent = {
  type: 'before_subagent_spawn', agent: 'task', invocationKind: 'task', spawnKey: LEAD.id, patterns: [HIGH],
};
const specialist: BeforeSubagentSpawnEvent = {
  type: 'before_subagent_spawn', agent: 'reviewer', invocationKind: 'task', patterns: [HIGH],
};

test('the native lease label and allocated collision suffix identify the same proof lane', () => {
  const label = nativeProofLeadName('L-meta-169', 'lead_complete_00000123456789ab');
  expect(label).toBe('Proof169x0123456789ab');
  expect(proofSpawnProblem({ ...nativeLead, spawnKey: label, patterns: [] }, MAIN)).toBeDefined();
  expect(proofSpawnProblem({ ...nativeLead, patterns: [] }, MAIN)).toBeDefined();
});

test('Main and native proof leads default high and accept only exact bounded effort choices', () => {
  expect(PROOF_DEFAULT_SELECTOR).toBe(HIGH);
  expect(isProofModel({ provider: 'openai-codex', id: 'gpt-6.2-sol' })).toBe(true);
  expect(isProofModel({ provider: 'openai-codex', id: 'gpt-6-luna' })).toBe(false);
  expect(isProofModel({ provider: 'openai', id: 'gpt-6.2-sol' })).toBe(false);
  for (const level of ['low', 'medium', 'high']) expect(isProofEffort(level)).toBe(true);
  for (const level of [undefined, 'off', 'inherit', 'auto', 'xhigh', 'max']) expect(isProofEffort(level)).toBe(false);
  expect(proofSpawnProblem(nativeLead, MAIN)).toBeUndefined();
  for (const model of [LOW, MEDIUM]) {
    expect(proofSpawnProblem({ ...nativeLead, patterns: [model] }, MAIN)).toBeUndefined();
  }
  expect(proofSpawnProblem({ ...nativeLead, patterns: [`${BARE}:xhigh`] }, MAIN)).toBeDefined();
  expect(proofSpawnProblem({ ...nativeLead, patterns: [HIGH, LOW] }, MAIN)).toBeDefined();
  expect(proofSpawnProblem({ ...nativeLead, modelRole: 'task' }, MAIN)).toBeDefined();
  expect(proofSpawnProblem({ ...nativeLead, invocationKind: 'eval' }, MAIN)).toBeDefined();
  expect(proofSpawnProblem({ ...nativeLead, spawnKey: 'OtherWork', patterns: [] }, MAIN)).toBeUndefined();
});

test('native task and eval spawn paths admit one concrete approved specialist selector', () => {
  for (const invocationKind of ['task', 'eval'] as const) {
    for (const model of [LOW, MEDIUM, HIGH]) {
      expect(proofSpawnProblem({ ...specialist, invocationKind, patterns: [model] }, LEAD)).toBeUndefined();
    }
    for (const model of DISALLOWED) {
      expect(proofSpawnProblem({ ...specialist, invocationKind, patterns: [model] }, LEAD)).toBeDefined();
    }
    expect(proofSpawnProblem({ ...specialist, invocationKind, patterns: [] }, LEAD)).toBeDefined();
    expect(proofSpawnProblem({ ...specialist, invocationKind, patterns: [LOW, HIGH] }, LEAD)).toBeDefined();
    expect(proofSpawnProblem({ ...specialist, invocationKind, modelRole: 'slow' }, LEAD)).toBeDefined();
  }
  expect(proofSpawnProblem({ ...specialist, patterns: [] }, { ...LEAD, parentId: 'AnotherOwner' })).toBeUndefined();
  expect(proofSpawnProblem({ ...specialist, patterns: [] }, { ...LEAD, id: 'ProofNotANativeLease' })).toBeUndefined();
});

test('raw proof task input rejects implicit or overridden choices, and preserves fixed role inputs', () => {
  expect(proofTaskProblem({ model: LOW }, LEAD)).toBeUndefined();
  expect(proofTaskProblem({ tasks: [{ model: MEDIUM }, { agent: 'scout' }] }, LEAD)).toBeUndefined();
  expect(proofTaskProblem({}, LEAD)).toBeDefined();
  expect(proofTaskProblem({ model: HIGH, effort: 'hi' }, LEAD)).toBeDefined();
  expect(proofTaskProblem({ tasks: [{ model: LOW }, { model: `${BARE}:max` }] }, LEAD)).toBeDefined();
  expect(proofTaskProblem({ model: [HIGH] }, LEAD)).toBeDefined();
  for (const agent of ['scout', 'sonic', 'frontier-analyst', 'frontier-specialist']) {
    expect(proofTaskProblem({ agent }, LEAD)).toBeUndefined();
    expect(proofTaskProblem({ agent, model: HIGH }, LEAD)).toBeDefined();
    expect(proofSpawnProblem({ ...specialist, agent, invocationKind: 'eval' }, LEAD)).toBeDefined();
  }
  for (const agent of ['scout', 'sonic']) {
    expect(proofSpawnProblem({ ...specialist, agent, patterns: [MEDIUM] }, LEAD)).toBeUndefined();
    expect(proofSpawnProblem({ ...specialist, agent, modelRole: 'smol' }, LEAD)).toBeDefined();
  }
  expect(proofSpawnProblem({ ...specialist, agent: 'frontier-specialist', patterns: [BARE] }, LEAD)).toBeUndefined();
});
