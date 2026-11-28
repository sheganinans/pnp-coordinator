"""One isolated, single-shot native Omp opportunity researcher."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Event
import time
from typing import Literal, TypedDict

import opportunity_workspace


class ResearchResult(TypedDict):
    decision: Literal['route', 'skip']
    premise: str
    approach: str
    donor_path: str


class ResearchError(RuntimeError):
    """Stable failure code; never includes untrusted text or provider diagnostics."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(f'opportunity research failed: {code}')


MODEL = 'openai-codex/gpt-6.2-sol'
PROFILE = 'pnp-live'
OMP_VERSION = '19.1.0'
TIMEOUT = 120
SESSION_RECEIPT = 'opportunity-session.json'
_TRANSCRIPT = 'research.jsonl'
_SESSION_ID = re.compile(r'[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}')
_ROOT = Path(__file__).resolve().parent
_ROLE = _ROOT / '.omp' / 'agents' / 'opportunity' / 'worker.md'
_HELPER = _ROOT / 'opportunity_workspace.py'
_TOOL = 'proof_shell'
POLICY_FILE = 'research-policy.json'
_POLICY_BYTES = 16 * 1024


@dataclass(frozen=True)
class ResearchPolicy:
    guidance: str
    revision: str


DEFAULT_POLICY = ResearchPolicy('', hashlib.sha256(b'{"version":1,"guidance":""}\n').hexdigest())
_GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
_STUDY_GAP = re.compile(r'L-study-[a-f0-9]{64}')
_SHA = re.compile(r'[a-f0-9]{40}')
_ADVISORY_REF = re.compile(
    r'(?:[1-9][0-9]*|https://github\.com/open-goat/pequalnp-proofs/actions/runs/[1-9][0-9]*'
    r'(?:/job/[1-9][0-9]*)?(?:#step:[1-9][0-9]*:[1-9][0-9]*)?)'
)
_APPROACH_FIELDS = ('First check: ', 'Bound: ', 'Observation: ', 'Pass: ', 'Fail: ', 'Limit: ')
# Forward only existing model routing and profile-location settings, never generic
# GitHub, cloud, shell, Bun, or Omp tool/extension configuration from the controller.
_MODEL_ENV = (
    'OPENAI_CODEX_OAUTH_TOKEN', 'OMP_AUTH_BROKER_URL', 'OMP_AUTH_BROKER_TOKEN',
    'OMP_AUTH_BROKER_SNAPSHOT_TTL_MS', 'OMP_AUTH_BROKER_SNAPSHOT_CACHE',
    'OMP_AUTH_BROKER_ACCOUNT_POOL_FILE', 'PI_CONFIG_DIR', 'XDG_CONFIG_HOME',
    'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'PI_PROXY',
    'PI_PROXY_OPENAI_CODEX', 'HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy',
    'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy', 'NODE_EXTRA_CA_CERTS',
)

# The stock print CLI's --no-tools restricts built-ins, not the actual registry:
# it can still register report_issue, MCP, or custom tools. The pinned native SDK
# can restrict the whole registry. This fixed host code is never sent to the model.
_BRIDGE = r'''
import { renameSync, writeFileSync } from 'node:fs';
const [sdk, role, receiptPath, transcript, expected, profile, ompVersion, maxSeconds, parent,
       python, helper, work, attempt, toolName] = process.argv.slice(2);
const [provider, id] = expected.split('/');
const owner = Number(parent);
const parentAlive = () => {
  if (process.ppid !== owner) process.exit(24);
};
parentAlive();
const watch = setInterval(parentAlive, 500);
const cwd = process.cwd();
const deadline = Date.now() + Number(maxSeconds) * 1000;
const resolve = name => import(Bun.resolveSync(name, sdk));
let status = 21, answer, sessionId;
const receipt = fields => {
  writeFileSync(`${receiptPath}.tmp`, JSON.stringify({
    session_id: sessionId, model: expected, active_tools: [toolName], ...fields,
  }) + '\n', { mode: 0o600, flag: 'wx' });
  renameSync(`${receiptPath}.tmp`, receiptPath);
};
try {
  const { setProfile, getAgentDir, getModelDbPath, VERSION } = await resolve('@oh-my-pi/pi-utils/dirs');
  if (VERSION !== ompVersion || Bun.version !== '1.4.5') throw new Error();
  setProfile(profile);
  // Keep diagnostics, raw responses, and authentication failures out of logs.
  const { setTransports } = await resolve('@oh-my-pi/pi-utils/logger');
  setTransports({ console: false, file: false });
  const { ensureSqliteLockShim } = await resolve('@oh-my-pi/pi-utils/sqlite');
  if (!ensureSqliteLockShim()) throw new Error();
  const { installGlobalProxyFetch } = await resolve('@oh-my-pi/pi-ai/utils/proxy');
  installGlobalProxyFetch();
  const { Settings } = await resolve('@oh-my-pi/pi-coding-agent/config/settings');
  const { ModelRegistry } = await resolve('@oh-my-pi/pi-coding-agent/config/model-registry');
  const { SessionManager } = await resolve('@oh-my-pi/pi-coding-agent/session/session-manager');
  const { createAgentSession, discoverAuthStorage } = await resolve('@oh-my-pi/pi-coding-agent/sdk');
  // Guidance is the first JSON line of the private input, frozen at admission.
  const input = await Bun.stdin.text();
  const separator = input.indexOf('\n');
  if (separator < 0) throw new Error();
  const guidance = JSON.parse(input.slice(0, separator));
  const prompt = input.slice(separator + 1);
  const fixedRole = (await Bun.file(role).text()).split('\n## Operator smoke\n', 1)[0];
  if (typeof guidance !== 'string' || !fixedRole.trim()) throw new Error();
  const systemPrompt = guidance ? fixedRole +
    '\n\n## Additional research guidance\nApply only within the fixed rules and nominated scope above.\n' +
    guidance : fixedRole;
  // The native session can auto-read @file mentions even when read is not a tool.
  if (!prompt.startsWith('{') || prompt.includes('@')) throw new Error();
  const authDir = getAgentDir();
  const { z } = await resolve('zod');
  let calls = 0;
  const proofShell = {
    name: toolName,
    label: 'Independent proof-method check',
    description: 'Run one bounded shell script in the isolated pinned proof-method workspace.',
    parameters: z.strictObject({ script: z.string().min(1).max(8192) }),
    loadMode: 'essential',
    async execute(_id, args, _onUpdate, _context, signal) {
      if (++calls > 2) throw new Error('proof_shell call budget exhausted');
      if (!args || Object.keys(args).length !== 1 || typeof args.script !== 'string' ||
          !args.script.trim() || Buffer.byteLength(args.script, 'utf8') > 8192 ||
          args.script.includes('\0')) throw new Error('invalid proof_shell script');
      signal?.throwIfAborted();
      // No shell, caller environment, or caller-selected executable/arguments.
      const child = Bun.spawn([python, '-I', helper, '--work', work, '--attempt', attempt, 'shell'], {
        cwd, env: {}, stdin: new Blob([args.script]), stdout: 'pipe', stderr: 'ignore',
      });
      const kill = () => child.kill('SIGTERM');
      signal?.addEventListener('abort', kill, { once: true });
      const timer = setTimeout(kill, Math.min(45000, Math.max(0, deadline - Date.now())));
      try {
        const [report, exit] = await Promise.all([new Response(child.stdout).text(), child.exited]);
        signal?.throwIfAborted();
        const text = report.length > 12000 ? report.slice(0, 12000) + '\n[report truncated]' : report;
        return { content: [{ type: 'text', text: text || 'No proof_shell report.' }],
                 details: { proof_shell_exit: exit } };
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener('abort', kill);
      }
    },
  };
  const profileSettings = await Settings.loadReadOnly({ cwd: authDir, agentDir: authDir });
  const settings = profileSettings.grantAuthority().overlay({
    'advisor.enabled': false, 'async.enabled': false, 'autolearn.enabled': false,
    'compaction.enabled': false, 'compaction.idleEnabled': false, 'compaction.midTurnEnabled': false,
    'contextPromotion.enabled': false, 'dev.autoqa': false, 'goal.enabled': false,
    'magicKeywords.enabled': false, 'plan.enabled': false, 'retry.modelFallback': false,
    'retry.usageAwareFallback': false, 'retry.rateLimitWalksChain': false,
    'spotlight.experiment.enabled': false, 'telemetry.otlpExportEnabled': false,
  });
  status = 22;
  const authStorage = await discoverAuthStorage(authDir, { settings, cwd });
  try {
    const modelRegistry = new ModelRegistry(authStorage, `${cwd}/models.yml`, {
      settings, ignoreLocalModelConfig: true, cacheDbPath: getModelDbPath(authDir),
    });
    const model = modelRegistry.find(provider, id);
    if (model?.provider !== provider || model.id !== id) throw new Error();
    // Opening this exact unused path with breadcrumbs suppressed neither lists
    // other sessions nor records this private file in the custom-session index.
    status = 21;
    if (await Bun.file(transcript).exists()) throw new Error();
    const sessionManager = await SessionManager.open(transcript, cwd, undefined, {
      initialCwd: cwd, suppressBreadcrumb: true,
    });
    if (sessionManager.getSessionFile() !== transcript || !sessionManager.isSessionOnDisk()) throw new Error();
    status = 22;
    const { session, modelFallbackMessage } = await createAgentSession({
      cwd, agentDir: cwd, additionalDirectories: [], bindProcessState: false,
      settings, sessionManager, modelRegistry, model, scopedModels: [{ model }],
      thinkingLevel: 'high', thinkingLevelCeiling: 'high', systemPrompt, deadline,
      disableModelFallback: true, disableServerSideFallback: true,
      assertDispatchModel: sent => {
        if (sent.provider !== provider || sent.id !== id) throw new Error('Recovery model route changed');
      },
      hasUI: false, autoApprove: true, autoTitle: false, allowSessionModelFallback: false, suppressAutoPrewalk: true,
      disableExtensionDiscovery: true, restrictToolNames: true, toolNames: [toolName],
      allowRestrictedCustomTools: true, customTools: [proofShell],
      enableMCP: false, enableLsp: false, enableIrc: false, skipPythonPreflight: true,
      skills: [], rules: [], noContextFiles: true, contextFiles: [], promptTemplates: [], slashCommands: [],
    });
    try {
      if (modelFallbackMessage || session.model?.provider !== provider || session.model.id !== id ||
          session.thinkingLevel !== 'high') throw new Error();
      status = 21;
      const onlyProofShell = names => names.length === 1 && names[0] === toolName;
      if (!onlyProofShell(session.getAllToolNames()) || !onlyProofShell(session.getActiveToolNames()) ||
          !onlyProofShell(session.agent.state.tools.map(tool => tool.name))) throw new Error();
      let started = false;
      session.subscribe(event => {
        if (event.type !== 'agent_start' || started) return;
        sessionId = sessionManager.getSessionId();
        receipt({});
        started = true;
      });
      status = 22;
      if (!await session.prompt(prompt, { expandPromptTemplates: false, runCommands: false, throwOnDrop: true })) {
        throw new Error();
      }
      const result = session.getLastAssistantMessage();
      if (result?.stopReason === 'aborted') status = Date.now() >= deadline ? 25 : 24;
      if (!result || result.provider !== provider || result.model !== id || !started ||
          result.stopReason === 'error' || result.stopReason === 'aborted') throw new Error();
      status = 23;
      const texts = result.content.filter(part => part.type === 'text');
      if (result.stopReason !== 'stop' || texts.length !== 1 ||
          result.content.some(part => part.type !== 'text' && part.type !== 'thinking') ||
          Buffer.byteLength(texts[0].text, 'utf8') > 8192) throw new Error();
      status = 21;
      await sessionManager.flush();
      if (sessionManager.getSessionFile() !== transcript || !sessionManager.isSessionOnDisk()) throw new Error();
      answer = texts[0].text;
    } finally {
      await session.dispose();
    }
  } finally {
    authStorage.close();
  }
  const saved = Bun.file(transcript);
  if (saved.size < 1 || saved.size > 4194304) throw new Error();
  const digest = new Bun.CryptoHasher('sha256').update(await saved.arrayBuffer()).digest('hex');
  receipt({ transcript_sha256: digest });
} catch {
  process.exit(status);
} finally {
  clearInterval(watch);
}
process.stdout.write(answer);
'''


def _text(value: object, limit: int, *, multiline: bool = False) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    return all(
        (ord(char) >= 32 and ord(char) != 127 and not 0xd800 <= ord(char) <= 0xdfff
         and (multiline or char not in ('\u0085', '\u2028', '\u2029')))
        or (multiline and char in '\t\n\r')
        for char in value
    )


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _pr_advisory(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {'number', 'head', 'kind', 'ref'}:
        return False
    ref = value['ref']
    return (
        type(value['number']) is int and 0 < value['number'] < 2**63
        and _matches(_SHA, value['head']) and value['kind'] in ('timeout', 'fault')
        and (type(ref) is int and 0 < ref < 2**63 or _text(ref, 180) and _matches(_ADVISORY_REF, ref))
    )


def _prepare(capsule: dict) -> tuple[bytes, set[str]]:
    keys = {'gap', 'statement', 'statement_sha256', 'accepted_pin', 'evidence', 'donors'}
    if not isinstance(capsule, dict) or set(capsule) != keys:
        raise ResearchError('capsule')
    if not _matches(_GAP, capsule['gap']) or not _text(capsule['gap'], 160):
        raise ResearchError('capsule')
    statement = capsule['statement']
    if (not _text(statement, 16_384, multiline=True)
            or hashlib.sha256(statement.encode('utf-8')).hexdigest() != capsule['statement_sha256']
            or not _matches(_SHA, capsule['accepted_pin'])):
        raise ResearchError('capsule')
    evidence = capsule['evidence']
    if (not isinstance(evidence, dict)
            or set(evidence) not in ({'kind', 'donor_blob'}, {'kind', 'donor_blob', 'pr'})
            or evidence['kind'] not in ('accepted-transfer', 'checker-fault', 'lead-study')
            or (evidence['kind'] == 'lead-study') != _matches(_STUDY_GAP, capsule['gap'])
            or (evidence['kind'] == 'lead-study' and 'pr' in evidence)
            or not _matches(_SHA, evidence['donor_blob'])
            or (evidence['kind'] == 'checker-fault' and 'pr' not in evidence)
            or ('pr' in evidence and not _pr_advisory(evidence['pr']))):
        raise ResearchError('capsule')
    donors = capsule['donors']
    if not isinstance(donors, list) or not 1 <= len(donors) <= 8:
        raise ResearchError('capsule')
    paths = set()
    for donor in donors:
        if not isinstance(donor, dict) or set(donor) != {'path', 'anchor', 'excerpt'}:
            raise ResearchError('capsule')
        path = donor['path']
        if (not _text(path, 380) or path.startswith('/') or '\\' in path or ':' in path
                or '..' in PurePosixPath(path).parts or PurePosixPath(path).as_posix() != path
                or path == '.' or not _text(donor['anchor'], 900)
                or not _text(donor['excerpt'], 8_192, multiline=True)):
            raise ResearchError('capsule')
        paths.add(path)
    # Encode @ as a JSON escape so Omp cannot preprocess mentions as attachments.
    payload = json.dumps(capsule, ensure_ascii=True, separators=(',', ':')).replace('@', r'\u0040').encode('ascii')
    if len(payload) > 65_536:
        raise ResearchError('capsule')
    return payload, paths


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate key')
    return obj


def read_policy(path: Path) -> ResearchPolicy:
    """Read a bounded atomic replacement, never a runtime configuration file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('not a regular research policy')
        raw = handle.read(_POLICY_BYTES + 1)
    if not 0 < len(raw) <= _POLICY_BYTES:
        raise ValueError('invalid research policy size')
    data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    if (not isinstance(data, dict) or set(data) != {'version', 'guidance'}
            or type(data['version']) is not int or data['version'] != 1
            or not isinstance(data['guidance'], str)):
        raise ValueError('unsupported research policy')
    guidance = data['guidance']
    if any(not (char.isprintable() or char == '\n') for char in guidance):
        raise ValueError('invalid research guidance')
    return ResearchPolicy(guidance.strip(), hashlib.sha256(raw).hexdigest())


def _parse_result(raw: bytes, paths: set[str]) -> ResearchResult:
    if not raw or len(raw) > 8192:
        raise ResearchError('result')
    try:
        obj = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ResearchError('result') from None
    if not isinstance(obj, dict) or set(obj) != {'decision', 'premise', 'approach', 'donor_path'}:
        raise ResearchError('result')
    decision, premise, approach, donor_path = (obj[k] for k in ('decision', 'premise', 'approach', 'donor_path'))
    if not _text(premise, 900) or not isinstance(approach, str) or not isinstance(donor_path, str):
        raise ResearchError('result')
    if decision == 'skip' and not approach and not donor_path:
        return {'decision': 'skip', 'premise': premise, 'approach': '', 'donor_path': ''}
    if decision != 'route' or donor_path not in paths or not _text(approach, 2_000, multiline=True):
        raise ResearchError('result')
    lines = approach.split('\n')
    if len(lines) != len(_APPROACH_FIELDS) or any(
        not line.startswith(prefix) or not _text(line[len(prefix):], 500)
        for prefix, line in zip(_APPROACH_FIELDS, lines)
    ) or not re.search(r'(?<![\w.+-])[1-9][0-9]*\b', lines[1][len(_APPROACH_FIELDS[1]):]):
        raise ResearchError('result')
    return {'decision': 'route', 'premise': premise, 'approach': approach, 'donor_path': donor_path}


def _session_info(path: Path) -> tuple[str, str]:
    try:
        with path.open('rb') as file:
            raw = file.read(1025)
        if len(raw) > 1024:
            raise ValueError()
        receipt = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError):
        raise ResearchError('isolation') from None
    if (not isinstance(receipt, dict)
            or set(receipt) != {'session_id', 'model', 'active_tools', 'transcript_sha256'}
            or receipt['model'] != MODEL or receipt['active_tools'] != [_TOOL]
            or not _matches(_SESSION_ID, receipt['session_id'])
            or not isinstance(receipt['transcript_sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', receipt['transcript_sha256'])):
        raise ResearchError('isolation')
    return receipt['session_id'], receipt['transcript_sha256']


def _native_observation(path: Path, transcript_sha: str, observation: str) -> dict | None:
    """Match an exact observation to a successful native call and its tool reply."""
    try:
        with path.open('rb') as file:
            raw = file.read(4_194_305)
        if not raw or len(raw) > 4_194_304 or hashlib.sha256(raw).hexdigest() != transcript_sha:
            raise ValueError()
        pending = {}
        seen = set()
        evidence = None
        for line in raw.splitlines():
            entry = json.loads(line, object_pairs_hook=_unique_object)
            if entry.get('type') != 'message':
                continue
            message = entry['message']
            if message['role'] == 'assistant':
                for part in message['content']:
                    if part['type'] != 'toolCall':
                        continue
                    call_id = part['id']
                    if (part['name'] != _TOOL or not _text(call_id, 256)
                            or call_id in seen):
                        raise ValueError()
                    seen.add(call_id)
                    pending[call_id] = part['arguments']
            elif message['role'] == 'toolResult':
                call_id = message['toolCallId']
                if message['toolName'] != _TOOL or call_id not in pending:
                    raise ValueError()
                args = pending.pop(call_id)
                details = message.get('details')
                if (message['isError'] is not False or not isinstance(details, dict)
                        or type(details.get('proof_shell_exit')) is not int
                        or details['proof_shell_exit'] != 0):
                    continue
                if not isinstance(args, dict) or set(args) != {'script'} or not isinstance(args['script'], str):
                    raise ValueError()
                for part in message['content']:
                    if part['type'] == 'text' and f'OBSERVED: {observation}' in part['text'].splitlines():
                        evidence = {
                            'tool_call_id': call_id,
                            'script_sha256': hashlib.sha256(args['script'].encode()).hexdigest(),
                            'report_sha256': hashlib.sha256(part['text'].encode()).hexdigest(),
                        }
        if pending:
            raise ValueError()
        return evidence
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise ResearchError('isolation') from None


def _write_receipt(path: Path, obj: dict) -> None:
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as file:
        json.dump(obj, file, sort_keys=True)
        file.write('\n')
    tmp.replace(path)


def _default_work() -> Path:
    # A staged package lives below the live work directory, whose SDK it reuses.
    for root in (_ROOT / '.workdir', *_ROOT.parents):
        if (root / 'native-runtime').is_dir():
            return root
    return _ROOT / '.workdir'


def _command(workspace: Path, attempt: Path, work: Path) -> tuple[list[str], dict[str, str]]:
    home = Path.home()
    omp = home / '.local' / 'state' / 'pnp' / 'runtime' / 'omp' / 'bin' / 'omp'
    sdk = work / 'native-runtime'
    if not os.access(omp, os.X_OK) or not (sdk / 'node_modules' / '@oh-my-pi' / 'pi-coding-agent').is_dir():
        raise ResearchError('launch')
    script = workspace / 'launch.mjs'
    script.write_text(_BRIDGE, encoding='utf-8')
    env = {key: os.environ[key] for key in _MODEL_ENV if key in os.environ}
    env.update(HOME=str(home), PATH='/usr/bin:/bin', BUN_BE_BUN='1', OMP_PROFILE=PROFILE,
               TMPDIR=str(workspace), TERM='dumb')
    return [str(omp), 'run', '--no-env-file', str(script), str(sdk), str(_ROLE),
            str(attempt / SESSION_RECEIPT), str(workspace / _TRANSCRIPT),
            MODEL, PROFILE, OMP_VERSION, str(TIMEOUT - 5), str(os.getpid()),
            str(Path(sys.executable).resolve()), str(_HELPER), str(work), str(attempt), _TOOL], env


def _signal_group(process: subprocess.Popen, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def _check_cancel(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ResearchError('interrupted')


def _run(command: list[str], env: dict[str, str], cwd: Path, payload: bytes, cancel: Event | None) -> bytes:
    _check_cancel(cancel)
    # An unlinked input file lets every bounded communicate() retry read only
    # stdout; an interrupted write to a pipe could otherwise strand the capsule.
    with tempfile.TemporaryFile(dir=cwd) as prompt:
        prompt.write(payload)
        prompt.seek(0)
        with subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True, stdin=prompt,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, umask=0o077) as process:
            deadline = time.monotonic() + TIMEOUT
            try:
                while True:
                    _check_cancel(cancel)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ResearchError('timeout')
                    try:
                        stdout, _ = process.communicate(timeout=min(remaining, 0.25) if cancel else remaining)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                _check_cancel(cancel)
            except BaseException as error:
                grace = min(3, deadline - time.monotonic())
                if grace > 0:
                    _signal_group(process, signal.SIGTERM)
                    try:
                        process.wait(timeout=grace)
                    except subprocess.TimeoutExpired:
                        pass
                _signal_group(process, signal.SIGKILL)
                if isinstance(error, KeyboardInterrupt):
                    raise ResearchError('interrupted') from None
                raise
            status = process.returncode
    if status != 0:
        code = {21: 'isolation', 22: 'model', 23: 'result', 24: 'interrupted', 25: 'timeout'}.get(status, 'launch')
        raise ResearchError('interrupted' if status < 0 else code)
    return stdout


def research(
    capsule: dict, attempt: Path, *, cancel: Event | None = None, work: Path | None = None,
    policy: ResearchPolicy = DEFAULT_POLICY,
) -> ResearchResult:
    """Run one native Omp session with only a bounded independent-check tool.

    `attempt` is an existing owner-private directory for this attempt only.
    `opportunity-session.json` appears when the native turn starts, not when a
    process is spawned. The native transcript is retained privately under
    `sessions/research.jsonl`; the launch and result receipts carry only safe
    summaries. A valid `skip` is a result, not a ResearchError.
    A set `cancel` interrupts this attempt, including any running process group.
    The immutable policy is supplied by the controller before executor submission.
    """
    payload, paths = _prepare(capsule)
    try:
        info = attempt.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ResearchError('isolation')
        attempt = attempt.resolve(strict=True)
        workspace = attempt / 'sessions'
        workspace.mkdir(mode=0o700)
        _write_receipt(attempt / 'opportunity-launch.json', {
            'model': MODEL, 'omp': OMP_VERSION, 'profile': PROFILE, 'wall_seconds': TIMEOUT,
            'mechanism': 'native-sdk-restrict-tool-names', 'active_tools': [_TOOL],
            'transcript': f'sessions/{_TRANSCRIPT}',
            'statement_sha256': capsule['statement_sha256'], 'accepted_pin': capsule['accepted_pin'],
            'donor_blob': capsule['evidence']['donor_blob'], 'capsule_sha256': hashlib.sha256(payload).hexdigest(),
            'policy_revision': policy.revision,
        })
    except OSError:
        raise ResearchError('isolation') from None
    record = attempt / 'opportunity-result.json'
    try:
        _check_cancel(cancel)
        try:
            work = (work if work is not None else _default_work()).resolve(strict=True)
            opportunity_workspace.prepare(work, capsule['accepted_pin'], attempt)
        except (OSError, RuntimeError, ValueError):
            raise ResearchError('workspace') from None
        _check_cancel(cancel)
        try:
            command, env = _command(workspace, attempt, work)
            launch_input = json.dumps(policy.guidance, ensure_ascii=True).encode('ascii') + b'\n' + payload
            raw = _run(command, env, workspace, launch_input, cancel)
        except OSError:
            raise ResearchError('launch') from None
        session_id, transcript_sha = _session_info(attempt / SESSION_RECEIPT)
        result = _parse_result(raw, paths)
        observation = (
            result['approach'].split('\n')[2].removeprefix('Observation: ')
            if result['decision'] == 'route' else ''
        )
        evidence = _native_observation(workspace / _TRANSCRIPT, transcript_sha, observation)
        if result['decision'] == 'route' and evidence is None:
            result = {'decision': 'skip', 'premise': 'No successful independent check attested the reported observation.',
                      'approach': '', 'donor_path': ''}
        _check_cancel(cancel)
        _write_receipt(record, {
            'status': 'complete', 'decision': result['decision'], 'donor_path': result['donor_path'],
            'session_id': session_id,
            'proof_shell': evidence if result['decision'] == 'route' else None,
            'result_sha256': hashlib.sha256(json.dumps(result, sort_keys=True).encode('ascii')).hexdigest(),
        })
        return result
    except ResearchError as error:
        try:
            _write_receipt(record, {'status': 'error', 'code': error.code})
        except OSError:
            raise ResearchError('isolation') from None
        raise
    except OSError:
        raise ResearchError('isolation') from None
