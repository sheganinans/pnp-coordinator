"""Turn typed PR observations into advisory reports in stable per-target Luna sessions."""
import json
import os
from pathlib import Path
import re
import subprocess

from brief import UUID
from frontier import encode
from frontier_sources import OUTSIDE, is_proof_path

REPO = Path(__file__).resolve().parent
MODEL = 'openai-codex/gpt-6-luna'
RULES = REPO / '.omp/agents/frontier-pr-summarizer.md'
TRANSITIONS = {'merged', 'closed', 'invalidated', 'unavailable'}
CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def lemma_target(path):
    if not isinstance(path, str) or not is_proof_path(path):
        raise ValueError('PR observation has no canonical lemma target')
    stem = path[len(OUTSIDE):-5]
    return stem.partition('__k')[0] if stem.startswith('V_') else stem


def transition(row):
    state = row['state']
    if state == 'open':
        return 'open-revised' if row.get('previous_state') else 'first-seen-open'
    if state not in TRANSITIONS:
        raise ValueError('unknown advisory state')
    return state


def group_rows(rows):
    groups = {}
    for row in rows:
        if row['kind'] != 'advisory':
            raise ValueError('accepted evidence must bypass PR summarization')
        groups.setdefault(lemma_target(row['path']), []).append(row)
    return groups


def validate_reports(payload, target, batch, rows):
    if (not isinstance(payload, dict) or payload.get('batch_id') != batch
            or payload.get('attempt_id') != batch or payload.get('target') != target
            or not isinstance(payload.get('reports'), list) or len(payload['reports']) != len(rows)):
        raise ValueError('Luna report does not match its PR batch')
    by_id = {str(row['seq']): row for row in rows}
    valid = []
    for entry in payload['reports']:
        if not isinstance(entry, dict) or set(entry) != {'observation_id', 'transition', 'summary'}:
            raise ValueError('invalid Luna report shape')
        ident = entry['observation_id']
        row = by_id.pop(ident, None) if isinstance(ident, str) else None
        if row is None or entry['transition'] != transition(row):
            raise ValueError('Luna report changed or duplicated an observed PR transition')
        text = entry['summary']
        if (not isinstance(text, str) or not text.strip() or len(text) > 240
                or CONTROL.search(text) or UUID.search(text)):
            raise ValueError('invalid Luna PR summary text')
        valid.append({**entry, 'kind': 'advisory', 'target': target, 'number': row['number'],
                      'path': row['path'], 'head': row.get('head'), 'blob': row.get('blob'),
                      'url': f"https://github.com/open-goat/pequalnp-proofs/pull/{row['number']}",
                      'attribution': 'unknown'})
    return valid


def lunatext(path):
    message = None
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            event = json.loads(line)
            if event.get('type') != 'message_end':
                continue
            candidate = event.get('message', {})
            if candidate.get('role') == 'assistant':
                if (candidate.get('model') != 'gpt-6-luna' or candidate.get('provider') != 'openai-codex'
                        or any(c.get('type') == 'toolCall' for c in candidate.get('content', []))):
                    raise ValueError('PR worker did not stay on the tool-free Luna route')
                message = candidate
    if message is None:
        raise ValueError('missing Luna assistant result')
    text = ''.join(c['text'] for c in message['content'] if c.get('type') == 'text')
    if len(text.encode()) > 16384:
        raise ValueError('oversized Luna PR report')
    return json.loads(text)


def summarize_target(state, account, batch, target, rows):
    session_dir = state / 'pr-sessions' / target
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = sorted(session_dir.glob('*.jsonl'))
    if len(existing) > 1:
        raise ValueError('ambiguous persisted Luna session for lemma target')
    sessions = ['--resume', str(existing[0])] if existing else []
    observations = [{**{key: val for key, val in row.items() if key != 'seq'},
                     'observation_id': str(row['seq'])} for row in rows]
    prompt = ('Use only the following typed public observations as evidence. '
              'Return the required JSON object, no fences.\n' + encode(
                  {'batch_id': batch, 'attempt_id': batch, 'target': target, 'observations': observations}))
    cmd = ['omp', '--config', '.omp/frontier-isolated.yml', '--no-extensions', '--no-skills', '--no-rules',
           '--no-context-files', '--no-tools', '--model', MODEL, '--system-prompt', str(RULES),
           '--session-dir', str(session_dir), '--mode', 'json', '-p', '--max-time', '90', *sessions, prompt]
    events = account / f'{target}.events.jsonl'
    env = os.environ.copy()
    env.pop('BUN_BE_BUN', None)
    with events.open('xb') as out, (account / f'{target}.stderr.log').open('xb') as err:
        subprocess.run(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                       timeout=100, check=True)
    actual = sorted(session_dir.glob('*.jsonl'))
    if len(actual) != 1 or (existing and actual != existing):
        raise ValueError('Luna did not retain the same canonical lemma session')
    return validate_reports(lunatext(events), target, batch, rows)


def summarize(state: Path, account: Path, batch: str, rows):
    groups = group_rows(rows)
    account.mkdir(mode=0o700, parents=True, exist_ok=False)
    (account / 'intent.json').write_text(encode({'batch': batch, 'targets': groups}) + '\n', encoding='utf-8')
    return [report for target, group in groups.items()
            for report in summarize_target(state, account, batch, target, group)]
