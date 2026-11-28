import hashlib
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest

from opportunity_worker import MODEL, ResearchError, ResearchResult, _parse_result, _prepare, _session_id, research


DONOR = 'PequalNP/Existing.lean'
CHECK = '\n'.join((
    'First check: Compare the two normal forms on a 3-vertex path, not on the target family.',
    'Bound: Enumerate 8 assignments on that fixed path.',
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

    def test_receipt_requires_exact_native_model_and_no_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / 'session.json'
            native_id = '018b8b60-abcd-7123-8123-001122334455'
            started = {'session_id': native_id, 'model': MODEL, 'active_tools': []}
            with self.assertRaisesRegex(ResearchError, 'isolation'):
                _session_id(receipt)
            receipt.write_text(json.dumps(started))
            self.assertEqual(_session_id(receipt), native_id)
            for invalid in ({'active_tools': ['read']}, {'model': 'another/model'}, {'session_id': 'fake'}):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ResearchError, 'isolation'):
                    receipt.write_text(json.dumps({**started, **invalid}))
                    _session_id(receipt)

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
