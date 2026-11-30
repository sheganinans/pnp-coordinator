#!/usr/bin/env python3
"""Read authoritative proof rejection and current desk state without mutations."""
from importlib import import_module
import json
import re
import sys
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


FIELDS = {'run', 'pr', 'head', 'blob', 'gap', 'path', 'digest', 'statement_sha256'}
MAX_REQUEST = 4096
MAX_STEP = 256 * 1024
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
STEP_URL = 'https://pequalnp.com/desk/step'
# Current /desk/step identifies open gaps even when they cannot be handed out
# now, and reports gaps at capacity as leased. Neither requires our old lease.
STEP_REASONS = frozenset({
    'at_cap', 'pr_open', 'reserved', 'resting_after_submit', 'resting_after_expiry',
    'twin_waiting', 'twin_primary_open',
})
STEP_FIELDS = frozenset({'gap', 'state', 'reason', 'say', 'next', 'handed_back'})


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _unique_object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), 'duplicate evidence field')
    return obj


def _matches_pr(pr, request, inbox):
    number, gap = request['pr'], request['gap']
    return (type(pr['number']) is int and pr['number'] == number
            and pr['html_url'] == f'{inbox.WEB}/pull/{number}'
            and pr['state'] == 'open' and pr['merged'] is False
            and type(pr['changed_files']) is int and pr['changed_files'] == 1
            and pr['user']['login'].lower() == inbox.publish.OWNER
            and pr['base']['ref'] == 'main' and inbox.exact_sha(pr['base']['sha'])
            and inbox.repository(pr['base']['repo']) == inbox.publish.REPO
            and inbox.repository(pr['head']['repo']) == inbox.publish.FORK
            and re.fullmatch(re.escape(gap) + r'-[0-9a-f]{16}', pr['head']['ref']) is not None
            and pr['head']['sha'] == request['head'])


def _run_identity(run):
    return run['id'], run['run_attempt'], run['head_sha'], run['run_started_at']


def verify(request, *, inbox, api):
    """Return only verified facts; the native owner still performs its own write CAS."""
    _require(isinstance(request, dict) and request.keys() == FIELDS, 'invalid evidence request fields')
    number, run_id, gap, path = (request[k] for k in ('pr', 'run', 'gap', 'path'))
    _require(all(inbox.positive(i) and i < 10**18 for i in (number, run_id))
             and all(inbox.exact_sha(request[k]) for k in ('head', 'blob'))
             and isinstance(gap, str) and inbox.publish.GAP.fullmatch(gap) is not None
             and path == f"lean/PEqualNP/Outside/{gap.replace('-', '_')}.lean"
             and all(isinstance(request[k], str) and inbox.SHA256.fullmatch(request[k]) is not None
                     for k in ('digest', 'statement_sha256')), 'invalid evidence request identity')

    run_route = f'actions/runs/{run_id}'
    run = api(run_route)
    _require(inbox.trusted_run(run) and run['id'] == run_id, 'untrusted authoritative run')
    base = run['head_sha']
    source = api(f'contents/{inbox.WORKFLOW}?ref={base}')
    workflow_blob = source.get('sha')
    _require((source.get('type'), source.get('path')) == ('file', inbox.WORKFLOW)
             and workflow_blob in inbox.REVIEWED_WORKFLOW_BLOBS, 'unreviewed authoritative workflow')

    # probe validates the checker job and terminal verdict group; the statement
    # hash is for the posted UTF-8 text verbatim, without trimming or a newline.
    evidence = inbox.probe(run, api)
    _require(evidence is not None and (
        evidence['pr'], evidence['head'], evidence['blob'], evidence['lemma'], evidence['file'],
        evidence['file_sha256'], evidence['statement_sha256'], evidence['kind'],
    ) == (number, request['head'], request['blob'], gap, path, request['digest'],
          request['statement_sha256'], 'check'), 'no exact authoritative proof rejection')

    pr_route = f'pulls/{number}'
    initial = api(pr_route)
    _require(_matches_pr(initial, request, inbox), 'stale or nonnative PR')
    files = api(f'{pr_route}/files?per_page=2')
    _require(isinstance(files, list) and len(files) == 1 and (
        files[0].get('filename'), files[0].get('status'), files[0].get('sha'),
    ) == (path, 'added', request['blob']), 'stale or inexact PR diff')
    ref = api('git/ref/heads/main')
    accepted = ref['object']
    _require(ref['ref'] == 'refs/heads/main' and accepted['type'] == 'commit'
             and inbox.exact_sha(accepted['sha']), 'invalid accepted ref')
    _require(api(f'contents/{path}?ref={accepted["sha"]}', missing=True) is None, 'proof path is already settled')
    current_run = api(run_route)
    _require(inbox.trusted_run(current_run) and _run_identity(current_run) == _run_identity(run),
             'authoritative run attempt changed')
    current = api(pr_route)
    _require(_matches_pr(current, request, inbox) and current['head']['ref'] == initial['head']['ref'],
             'PR changed during evidence verification')
    return dict(request, kind='check', verdict='REJECTED', attempt=run['run_attempt'],
                checker_base=base, workflow_blob=workflow_blob)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _public_step(gap):
    request = Request(f'{STEP_URL}?{urlencode({"gap": gap})}', method='GET',
                      headers={'Accept': 'application/json'})
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=6) as response:
        _require(response.status == 200, 'unexpected desk response status')
        body = response.read(MAX_STEP + 1)
    _require(len(body) <= MAX_STEP, 'oversized desk response')
    return json.loads(body, object_pairs_hook=_unique_object)


def verify_step(request, public_step):
    _require(isinstance(request, dict) and request.keys() == {'gap'}, 'invalid desk request')
    gap = request['gap']
    _require(isinstance(gap, str) and GAP.fullmatch(gap) is not None, 'invalid gap identity')
    step = public_step(gap)
    _require(isinstance(step, dict) and step.get('gap') == gap, 'desk gap mismatch')
    state = step.get('state')
    _require(state in ('open', 'leased'), 'desk gap is not active')
    fields = STEP_FIELDS | {'holders', 'since'} if state == 'leased' else STEP_FIELDS
    _require(step.keys() <= fields and isinstance(step.get('say'), str), 'unrecognized desk response')
    _require('next' not in step or isinstance(step['next'], str), 'unrecognized desk next hint')
    _require('handed_back' not in step or isinstance(step['handed_back'], dict),
             'unrecognized desk handback summary')
    _require('reason' not in step or step['reason'] in STEP_REASONS, 'unrecognized desk reason')
    if state == 'leased':
        _require(type(step.get('holders')) is int and step['holders'] > 0
                 and isinstance(step.get('since'), str), 'unrecognized leased step')
    return {'gap': gap, 'state': state}


def main(argv=None, *, api=None, public_step=_public_step):
    if argv is None:
        argv = sys.argv[1:]
    try:
        raw = sys.stdin.readline(MAX_REQUEST + 1)
        _require(len(raw) <= MAX_REQUEST and raw.endswith('\n'), 'invalid request frame')
        request = json.loads(raw, object_pairs_hook=_unique_object)
        if argv == ['step']:
            receipt = verify_step(request, public_step)
        elif not argv:
            inbox = import_module('repair_inbox')
            receipt = verify(request, inbox=inbox, api=inbox.get if api is None else api)
        else:
            return 2
    except Exception:
        # No subprocess traceback, response, credential or request goes to logs.
        return 1
    print(json.dumps(receipt, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
