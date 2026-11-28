import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from opportunity_worker import (
    MODEL, SESSION_RECEIPT, ResearchError, ResearchResult, _native_observation,
    _parse_result, _prepare, _session_info, research,
)


DONOR = 'PequalNP/Existing.lean'
SESSION = '018b8b60-abcd-7123-8123-001122334455'
OBSERVATION = '8 assignments matched'
CHECK = '\n'.join((
    'First check: Compare the two normal forms on a 3-vertex path, not on the target family.',
    'Bound: Enumerate 8 assignments on that fixed path.',
    f'Observation: {OBSERVATION}',
    'Pass: Their values agree in all assignments.',
    'Fail: A differing assignment refutes this transfer check.',
    'Limit: This says nothing about the unleased target.',
))


def capsule() -> dict:
    statement = '∀ x : Nat, x ≤ x'
    return {
        'gap': 'L-meta-1',
        'statement': statement,
        'statement_sha256': hashlib.sha256(statement.encode()).hexdigest(),
        'accepted_pin': 'a' * 40,
        'evidence': {'kind': 'accepted-transfer', 'donor_blob': 'b' * 40},
        'donors': [{'path': DONOR, 'anchor': 'lines 10–12', 'excerpt': 'Example @/home/private/file\n∀ x, x = x'}],
    }


def route(**override) -> dict:
    return {'decision': 'route', 'premise': 'The donor uses a normal form under a finite-domain hypothesis.',
            'approach': CHECK, 'donor_path': DONOR, **override}


class ResearchCapsuleTests(unittest.TestCase):
    def test_capsule_preserved_as_literal_json_not_omp_file_mentions(self):
        trusted_shape = capsule()
        payload, paths = _prepare(trusted_shape)
        self.assertEqual(paths, {DONOR})
        self.assertEqual(json.loads(payload), trusted_shape)
        self.assertNotIn(b'@', payload)
        self.assertNotIn(b'@/home', payload)

    def test_public_checker_fault_shape(self):
        value = capsule()
        value['evidence'] = {
            'kind': 'checker-fault', 'donor_blob': 'b' * 40,
            'pr': {'number': 19, 'head': 'c' * 40, 'kind': 'timeout',
                   'ref': 'https://github.com/open-goat/pequalnp-proofs/actions/runs/83/job/4#step:3:1'},
        }
        self.assertEqual(json.loads(_prepare(value)[0]), value)
        for invalid in (
            {'body': 'raw third-party text'}, {'number': True}, {'head': 'c' * 12},
            {'kind': 'failed-maybe'}, {'ref': 'https://github.com/other/repo/actions/runs/83'},
            {'ref': 'https://github.com/open-goat/pequalnp-proofs/actions/runs/83?token=abc'},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ResearchError, 'capsule'):
                bad = {**value, 'evidence': {**value['evidence'], 'pr': {**value['evidence']['pr'], **invalid}}}
                _prepare(bad)

    def test_capsule_rejects_unbounded_or_untyped_fields(self):
        value = capsule()
        donor = value['donors'][0]
        for invalid in (
            {'statement_sha256': 'unverified'}, {'accepted_pin': 'a' * 12}, {'pr_body': 'text'},
            {'evidence': {'kind': 'checker-fault', 'donor_blob': 'b' * 40}},
            {'donors': []}, {'donors': [donor] * 9}, {'donors': [{**donor, 'path': '../Existing.lean'}]},
            {'donors': [{**donor, 'path': 'a//b'}]}, {'donors': [{**donor, 'anchor': ''}]},
            {'donors': [{**donor, 'excerpt': 'x' * 8193}]},
        ):
            with self.subTest(field=next(iter(invalid))), self.assertRaisesRegex(ResearchError, 'capsule'):
                _prepare({**value, **invalid})

    def test_attempt_must_be_private_and_not_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / 'shared'
            shared.mkdir()
            shared.chmod(0o750)
            alias = root / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            for bad in (root / 'missing', shared, alias):
                with self.subTest(path=bad.name), self.assertRaisesRegex(ResearchError, 'isolation'):
                    research(capsule(), bad)
            self.assertFalse((shared / 'sessions').exists())
            self.assertFalse((root / 'sessions').exists())

    def test_receipt_requires_exact_native_model_and_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / 'session.json'
            native_id = SESSION
            started = {'session_id': native_id, 'model': MODEL, 'active_tools': ['proof_shell'],
                       'transcript_sha256': 'a' * 64}
            with self.assertRaisesRegex(ResearchError, 'isolation'):
                _session_info(receipt)
            receipt.write_text(json.dumps(started))
            self.assertEqual(_session_info(receipt), (native_id, 'a' * 64))
            for invalid in ({'active_tools': []}, {'active_tools': ['proof_shell', 'read']},
                            {'model': 'another/model'}, {'session_id': 'fake'}):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ResearchError, 'isolation'):
                    receipt.write_text(json.dumps({**started, **invalid}))
                    _session_info(receipt)

    def test_cancel_before_launch_records_interrupted_not_skip(self):
        cancel = Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as tmp:
            attempt = Path(tmp)
            with self.assertRaisesRegex(ResearchError, 'interrupted'):
                research(capsule(), attempt, cancel=cancel)
            self.assertFalse((attempt / 'opportunity-session.json').exists())
            self.assertEqual(json.loads((attempt / 'opportunity-result.json').read_text()),
                             {'status': 'error', 'code': 'interrupted'})


class ResearchResultTests(unittest.TestCase):
    def parse(self, result: dict) -> ResearchResult:
        return _parse_result(json.dumps(result).encode(), {DONOR})

    def test_exact_route_and_skip(self):
        self.assertEqual(self.parse(route()), route())
        skip = {'decision': 'skip', 'premise': 'The donor excerpt does not establish the finite-domain hypothesis.',
                'approach': '', 'donor_path': ''}
        self.assertEqual(self.parse(skip), skip)

    def test_rejects_wrappers_truncation_duplicates_and_non_utf8(self):
        raw = json.dumps(route()).encode()
        for bad in (
            b'```json\n' + raw + b'\n```', b'Here is the result: ' + raw,
            b'{"result":' + raw + b'}', raw[:-1], raw + b'{}',
            b'{"decision":"skip",' + raw[1:], raw.replace(b'normal', b'\xff'), b'',
        ):
            with self.subTest(bad=bad[:16]), self.assertRaisesRegex(ResearchError, 'result'):
                _parse_result(bad, {DONOR})

    def test_rejects_unbound_donor_invalid_enums_and_incomplete_checks(self):
        for invalid in (
            {'decision': 'ready'}, {'decision': ['route']}, {'premise': ' '}, {'premise': 3},
            {'donor_path': 'Other.lean'}, {'donor_path': DONOR + ' '}, {'basis': 'advisory PR'},
            {'approach': 'Try it.'}, {'approach': CHECK.replace('8', 'some')},
            {'approach': CHECK.replace('Pass: ', 'Maybe: ')}, {'approach': CHECK.split('\nLimit:')[0]},
            {'decision': 'skip', 'donor_path': '', 'approach': CHECK},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ResearchError, 'result'):
                self.parse(route(**invalid))


def write_native_transcript(path, *, observation=OBSERVATION, exit_code=0, name='proof_shell'):
    call = {'type': 'toolCall', 'id': 'call_1', 'name': name,
            'arguments': {'script': 'printf "OBSERVED: %d assignments matched\\n" "$((2 ** 3))"'}}
    report = {'role': 'toolResult', 'toolName': name, 'toolCallId': 'call_1', 'isError': False,
              'details': {'proof_shell_exit': exit_code},
              'content': [{'type': 'text', 'text': f'OBSERVED: {observation}\nexit: {exit_code}\n'}]}
    path.write_text('\n'.join(map(json.dumps, (
        {'type': 'title', 'title': 'Native research'},
        {'type': 'message', 'message': {'role': 'assistant', 'content': [call]}},
        {'type': 'message', 'message': report},
    ))) + '\n')
    return hashlib.sha256(path.read_bytes()).hexdigest()


class NativeEvidenceTests(unittest.TestCase):
    def test_only_successful_matching_native_output_attests_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / 'transcript.jsonl'
            signed = write_native_transcript(transcript)
            self.assertEqual(_native_observation(transcript, signed, OBSERVATION)['tool_call_id'], 'call_1')
            self.assertIsNone(_native_observation(transcript, signed, OBSERVATION[:10]))
            failed = write_native_transcript(transcript, exit_code=1)
            self.assertIsNone(_native_observation(transcript, failed, OBSERVATION))
            with self.assertRaisesRegex(ResearchError, 'isolation'):
                _native_observation(transcript, signed, OBSERVATION)
            disallowed = write_native_transcript(transcript, name='bash')
            with self.assertRaisesRegex(ResearchError, 'isolation'):
                _native_observation(transcript, disallowed, OBSERVATION)

    def test_research_prepares_exact_pin_and_routes_only_attested_check(self):
        for observed in (OBSERVATION, 'unrelated output'):
            with self.subTest(observed=observed), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                attempt = work / 'attempt'
                attempt.mkdir(mode=0o700)
                value = capsule()

                def run(_cmd, _env, cwd, launch_input, _cancel):
                    prepare.assert_called_once_with(work, value['accepted_pin'], attempt)
                    guidance, payload = launch_input.split(b'\n', 1)
                    self.assertEqual(json.loads(guidance), '')
                    self.assertEqual(json.loads(payload), value)
                    digest = write_native_transcript(cwd / 'research.jsonl', observation=observed)
                    (attempt / SESSION_RECEIPT).write_text(json.dumps(
                        {'session_id': SESSION, 'model': MODEL, 'active_tools': ['proof_shell'],
                         'transcript_sha256': digest},
                    ))
                    return json.dumps(route()).encode()

                with (patch('opportunity_worker.opportunity_workspace.prepare') as prepare,
                      patch('opportunity_worker._command', return_value=([], {})),
                      patch('opportunity_worker._run', side_effect=run)):
                    result = research(value, attempt, work=work)
                receipt = json.loads((attempt / 'opportunity-result.json').read_text())
                self.assertEqual(receipt['decision'], result['decision'])
                if observed == OBSERVATION:
                    self.assertEqual(result, route())
                    self.assertEqual(receipt['proof_shell']['tool_call_id'], 'call_1')
                else:
                    self.assertEqual(result['decision'], 'skip')
                    self.assertIsNone(receipt['proof_shell'])


class LiveRelaySmoke(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('PNP_OPPORTUNITY_SMOKE_WORK'), 'opt-in live model relay smoke')
    def test_independent_route(self):
        work = Path(os.environ['PNP_OPPORTUNITY_SMOKE_WORK']).resolve(strict=True)
        git = ['git', '--git-dir=' + str(work / 'frontier' / 'collection' / 'main.git')]
        pin = subprocess.check_output([*git, 'rev-parse', 'refs/frontier/accepted-main'], text=True).strip()
        donor = 'lean/PEqualNP/MetaComplexity/Helpers/LocalFinite.lean'
        spec = f'{pin}:{donor}'
        blob = subprocess.check_output([*git, 'rev-parse', spec], text=True).strip()
        source = subprocess.check_output([*git, 'show', spec], text=True)
        excerpt = source[source.index('  have hsB'):source.index('end PEqualNP')]
        statement = (
            'Synthetic scope (not a posted item): assess the donor method for a symbolic '
            'unbounded resource expression. A separate bounded check can enumerate natural pairs '
            '(s, B) and compare s + 1 ≤ B with s ≤ B - 1 for B > 0, without attempting the scope.'
        )
        value = {
            'gap': 'L-smoke-successor-bound', 'statement': statement,
            'statement_sha256': hashlib.sha256(statement.encode()).hexdigest(), 'accepted_pin': pin,
            'evidence': {'kind': 'accepted-transfer', 'donor_blob': blob},
            'donors': [{'path': donor, 'anchor': 'finite: hsB, hsk, hbase', 'excerpt': excerpt}],
        }
        base = work / 'proof-recovery'
        base.mkdir(mode=0o700, exist_ok=True)
        attempts = base / 'attempts'
        attempts.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='relay-smoke-', dir=attempts) as tmp:
            attempt = Path(tmp)
            result = research(value, attempt, work=work)
            self.assertEqual(result['decision'], 'route', result)
            started = json.loads((attempt / SESSION_RECEIPT).read_text())
            self.assertEqual(started['active_tools'], ['proof_shell'])
            receipt_path = attempt / 'opportunity-result.json'
            receipt = json.loads(receipt_path.read_text())
            self.assertEqual(receipt['session_id'], started['session_id'])
            self.assertEqual(receipt_path.stat().st_mode & 0o777, 0o600)
            observation = result['approach'].split('\n')[2].removeprefix('Observation: ')
            evidence = _native_observation(attempt / 'sessions' / 'research.jsonl', started['transcript_sha256'],
                                           observation)
            self.assertIsNotNone(evidence)
            self.assertEqual(evidence, receipt['proof_shell'])
