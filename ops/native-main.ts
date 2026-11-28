import { realpathSync, statSync } from 'node:fs';
import { appendFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import type { AgentSession, CreateAgentSessionOptions, ExtensionAPI } from '@oh-my-pi/pi-coding-agent';
import { attachNativeDispatch } from './native_dispatch';
import { isProofEffort, isProofModel, PROOF_DEFAULT_EFFORT, PROOF_MODEL } from './project-model-routing';

// native-main.sh pins the SDK/engine, exact transcript, profile and exclusive
// owner lock. This uses the stock CLI's existing TUI factory, not a second UI
// or a second writer on the same transcript.
const [root, runtime, python, sessionFile, mode, isolatedSessions] = process.argv.slice(2);
const profile = process.env.OMP_PROFILE;
if (!root || !runtime || !python || !sessionFile ||
    !(mode === 'run' ? profile === 'pnp-live' :
      (mode === 'run-local' || mode === 'check-local') && profile === '')) {
  throw new Error('Use ops/native-main.sh with an exact saved Main session.');
}
const moduleAt = (name: string) => import(Bun.resolveSync(name, runtime));
const { setProfile } = await moduleAt('@oh-my-pi/pi-utils');
setProfile(profile || undefined);
// Daemon negotiation orders builds by executable/source mtimes. Do not
// let this frontend replace the compiled supervisor and its live services.
const { daemonBuildId } = await moduleAt('@oh-my-pi/pi-coding-agent/daemon/build');
const engine = statSync(process.execPath);
const stockStamp = Math.floor(engine.mtimeMs) * 1000 + engine.size % 1000;
const [sdkVersion, sdkStamp] = daemonBuildId().split('+');
if (sdkVersion !== '19.1.0' || !Number.isSafeInteger(Number(sdkStamp)) || Number(sdkStamp) > stockStamp) {
  throw new Error('Native SDK build timestamps must not supersede the pinned Omp supervisor.');
}
const isolated = mode === 'run';
const { sessionDirForCwd } = await moduleAt('@oh-my-pi/pi-coding-agent/session/session-paths');
const sessions = realpathSync(isolated ? isolatedSessions : sessionDirForCwd(root));
if (dirname(sessionFile) !== sessions) {
  throw new Error('Saved Main transcript is not in the selected project session directory.');
}
if (mode === 'check-local') {
  console.log(`Native launcher preflight passed for ${sessionFile}`);
  process.exit(0);
}
const { createAgentSession } = await moduleAt('@oh-my-pi/pi-coding-agent');
const { runRootCommand } = await moduleAt('@oh-my-pi/pi-coding-agent/main');
const { parseArgs } = await moduleAt('@oh-my-pi/pi-coding-agent/cli/args');

const routingExtension = join(root, 'ops/project-model-routing.ts');
const argv = [...(isolated ? ['--config', join(root, 'ops/ec2-isolated.yml'), '--no-extensions'] : []),
  '--extension', routingExtension, '--session-dir', sessions, '--resume', sessionFile];
await runRootCommand(parseArgs(argv), argv, {
  async createAgentSession(options: CreateAgentSessionOptions) {
    let session: AgentSession | undefined;
    let active: { stop(): Promise<void> } | undefined;
    const report = (event: object, failed: () => void) => {
      void appendFile(join(root, '.workdir/native-dispatch-events.jsonl'),
        JSON.stringify({ at: new Date().toISOString(), pid: process.pid, event }) + '\n', { mode: 0o600 }).catch(failed);
    };
    const owner = (pi: ExtensionAPI) => {
      const refuse = (_event: unknown, ctx: { ui: { notify(message: string, level: 'warning'): void } }) => {
        ctx.ui.notify('This terminal owns one Main transcript. Stop it before opening a different session.', 'warning');
        return { cancel: true };
      };
      pi.on('session_before_switch', refuse);
      pi.on('session_before_branch', refuse);
      pi.on('session_before_tree', refuse);
      pi.on('session_start', async (_event, ctx) => {
        if (active || ctx.mode !== 'tui' || ctx.agent.kind !== 'main') return;
        const warn = (message: string) => ctx.ui.notify(message, 'warning');
        const failed = () => warn('Could not save a native dispatch event; inspect the exact lease ledger.');
        if (!session || session.sessionFile !== sessionFile ||
            !isProofModel(session.model) || !isProofEffort(session.configuredThinkingLevel())) {
          report({ state: 'blocked', reason: 'owner-or-model' }, failed);
          warn(`Native dispatch is stopped: verify the exact Main transcript and ${PROOF_MODEL} route.`);
          return;
        }
        try {
          active = await attachNativeDispatch(session, { root, runtime, python, sessionFile, report: event => {
            report(event, failed);
            if (event.state === 'fault') warn(`Native dispatch ${event.operation} needs review${event.gap ? `: ${event.gap}` : ''}.`);
          } });
          report({ state: 'attached' }, failed);
        } catch {
          report({ state: 'blocked', reason: 'native-attachment' }, failed);
          warn('Native dispatch could not attach; inspect the owning Main session before using the manual fallback.');
        }
      });
      pi.on('session_shutdown', async () => { await active?.stop(); });
    };
    const built = await createAgentSession({ ...options,
      ...(isolated ? { enableMCP: false, disableExtensionDiscovery: true } : {}),
      model: undefined,
      modelPattern: PROOF_MODEL,
      thinkingLevel: PROOF_DEFAULT_EFFORT,
      thinkingLevelCeiling: PROOF_DEFAULT_EFFORT,
      disableModelFallback: true,
      disableServerSideFallback: true,
      prewalk: undefined,
      suppressAutoPrewalk: true,
      assertDispatchModel(model) {
        options.assertDispatchModel?.(model);
        if (!isProofModel(model) || !isProofEffort(session?.configuredThinkingLevel()) ||
            !isProofEffort(session?.thinkingLevel)) {
          throw new Error(`Native Main requires ${PROOF_MODEL} with low, medium or high effort.`);
        }
      },
      topLevelExtensions: [...(options.topLevelExtensions ?? []), owner] });
    session = built.session;
    const runner = session.extensionRunner;
    const routingLoaded = runner?.getLoadedExtensions().some(extension =>
      extension.resolvedPath === routingExtension && extension.handlers.has('before_subagent_spawn') &&
      runner.isExtensionActive(extension.path));
    if (!routingLoaded || built.modelFallbackMessage || !session.model || !isProofModel(session.model) ||
        !session.modelRegistry.hasConfiguredAuth(session.model) ||
        session.configuredThinkingLevel() !== PROOF_DEFAULT_EFFORT || session.thinkingLevel !== PROOF_DEFAULT_EFFORT) {
      await session.dispose();
      throw new Error(`Native Main could not bind the bounded route ${PROOF_MODEL}:${PROOF_DEFAULT_EFFORT}.`);
    }
    return built;
  },
});
