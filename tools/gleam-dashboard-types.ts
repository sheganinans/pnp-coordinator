// Read-only observer projection. Null means unknown, never zero or healthy.
export interface AttemptView {
  id: number;
  lane: string;
  phase: string;
  startedAt: number | null;
  endedAt: number | null;
  firstTokenMs: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  cachedInputTokens: number | null;
}
export interface AgentView {
  id: number;
  parent: number | null;
  role: string;
  phase: string;
  lastActivityAt: number | null;
  attempt: AttemptView | null;
}
export interface SlotView {
  gap: string;
  generation: string | null;
  scopePhase: string | null;
  available: boolean;
  // One slot is one admitted grant tree, not one child or active lane.
  working: boolean | null;
  lastActivityAt: number | null;
  lease: {
    issuedAt: number | null;
    expiresAt: number | null;
    lastAcknowledgedBeatAt: number | null;
    admitted: boolean | null;
    terminal: boolean | null;
    halted: boolean | null;
    closed: boolean | null;
  };
  release: { state: string; replyStatus: number | null; at: number | null };
  publication: { state: string; pr: number | null; checkedCandidates: number | null };
  agents: AgentView[];
  issues: string[];
}
export interface GenerationView {
  name: string;
  available: boolean;
  bootSha256: string | null;
  activeSha256: string | null;
  abi: number | null;
  paused: boolean | null;
}
export interface DashboardSnapshot {
  version: 1;
  observedAt: number;
  owner: {
    available: boolean;
    pid: number | null;
    armed: boolean | null;
    stopped: boolean | null;
    capacity: number | null;
    charged: number | null;
    pendingTakes: number | null;
    pendingOperations: number | null;
  };
  stop: {
    marker: 'present' | 'absent' | 'unknown';
    checkedAt: number | null;
    freshness: 'fresh' | 'stale' | 'unknown';
    // The persisted latch does not prove an upstream STOP or its original cause.
    reason: string | null;
  };
  route: { available: boolean; active: string | null };
  slots: SlotView[];
  generations: GenerationView[];
  issues: string[];
}
