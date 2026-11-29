import { realpathSync, statSync } from 'node:fs';
import { appendFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import type { AgentSession, CreateAgentSessionOptions, ExtensionAPI } from '@oh-my-pi/pi-coding-agent';
import { attachNativeDispatch } from './native_dispatch';
import { loadNativeOssPin } from './native-oss-transport';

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

const argv = [...(isolated ? ['--config', join(root, 'ops/ec2-isolated.yml'), '--no-extensions'] : []),
  '--session-dir', sessions, '--resume', sessionFile];
await runRootCommand(parseArgs(argv), argv, {
  async createAgentSession(options: CreateAgentSessionOptions) {
    let session: AgentSession | undefined;
    let routeChanged = true;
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
        if (!session || session.sessionFile !== sessionFile || routeChanged || session.model?.provider !== 'openai-codex') {
          report({ state: 'blocked', reason: 'owner-or-model' }, failed);
          warn('Native dispatch is stopped: verify the exact Main transcript and configured Codex route.');
          return;
        }
        try {
          active = await attachNativeDispatch(session, { root, runtime, python, sessionFile,
            ...(isolated ? { loadOssPin: owner => loadNativeOssPin(owner, runtime,
              join(homedir(), '.pnp-credentials/cerebras.key'), () => {
                report({ state: 'fault', operation: 'oss', reason: 'provider-limit' }, failed);
                warn('Cerebras credit limit reached; new proof workers use Sol.');
              }) } : {}),
            report: event => {
              report(event, failed);
              if (event.state === 'fault') warn(`Native dispatch ${event.operation} needs review${event.gap ? `: ${event.gap}` : ''}.`);
            },
          });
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
      topLevelExtensions: [...(options.topLevelExtensions ?? []), owner] });
    session = built.session;
    routeChanged = Boolean(built.modelFallbackMessage);
    return built;
  },
});
