import hashlib
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest

from s3_archive_store import ArchiveStoreError, publish


_BUCKET = 'approved-archive-bucket'
_OWNER = '123456789012'
_PREFIX = 'cold/production'
_BODY = b'archive payload\n'
_SHA256 = hashlib.sha256(_BODY).hexdigest()
_KEY = f'{_PREFIX}/sha256/{_SHA256}'
_VERSION = 'version-1'

_FAKE_AWS = r'''
from base64 import b64encode
import hashlib
import json
import os
from pathlib import Path
import sys

root = Path(__file__).parent
config = json.loads((root / 'config.json').read_text())
remote = root / 'object'
args = sys.argv[1:]
assert args[:5] == ['--output', 'json', '--color', 'off', 's3api']
assert os.environ['AWS_MAX_ATTEMPTS'] == '1'
assert os.environ['AWS_PAGER'] == ''
assert os.environ['AWS_IGNORE_CONFIGURED_ENDPOINT_URLS'] == 'true'
command, *params = args[5:]
with (root / 'calls').open('a') as log:
    print(command, file=log)

path = Path(params.pop()) if command == 'get-object' else None
if command == 'list-objects-v2':
    assert params.pop() == '--no-paginate'
flags = dict(zip(params[::2], params[1::2], strict=True))
assert flags.pop('--bucket') == config['bucket']
assert flags.pop('--expected-bucket-owner') == config['owner']


def fail(code, status=254):
    assert command in ('head-object', 'put-object', 'get-object', 'list-objects-v2')
    operation = ''.join(part.title() for part in command.split('-'))
    prefix = 'aws: [ERROR]: ' if config.get('current_cli_errors') else ''
    retries = ' (reached max retries: 0)' if config.get('current_cli_errors') else ''
    print(f'{prefix}An error occurred ({code}) when calling the {operation} operation{retries}: RAW_SESSION_RECEIPT',
          file=sys.stderr)
    sys.exit(status)


if command == 'list-objects-v2':
    assert flags == {'--prefix': config['key'], '--max-keys': '1'}
    if config.get('list_denied'):
        fail('AccessDenied')
    suffix = config.get('list_suffix')
    items = ([{'Key': config['key'] + suffix}] if suffix is not None else
             [{'Key': config['key']}] if remote.exists() else [])
    print(json.dumps(dict(Name=config.get('list_bucket', config['bucket']),
                          Prefix=config.get('list_prefix', config['key']),
                          IsTruncated=config.get('list_truncated', False),
                          KeyCount=len(items), Contents=items)))
    sys.exit()

assert flags.pop('--key') == config['key']
if command == 'put-object':
    assert flags.pop('--if-none-match') == '*'
    assert flags.pop('--server-side-encryption') == 'AES256'
    content = Path(flags.pop('--body')).read_bytes()
    digest = hashlib.sha256(content)
    assert digest.hexdigest() == config['sha256']
    assert flags.pop('--checksum-sha256') == b64encode(digest.digest()).decode('ascii')
    assert flags.pop('--content-length') == str(len(content))
    assert not flags  # No ACL, grant, or endpoint override.
    assert json.loads((root / 'evidence.json').read_text()) == dict(
        state='put_pending', bucket=config['bucket'], key=config['key'],
        expected_bucket_owner=config['owner'], sha256=config['sha256'], size=len(content))
    mode = config.get('put')
    if mode == 'unsupported':
        fail('UnknownOption', status=252)
    if mode == 'uncertain_absent':
        fail('RequestTimeout')
    if mode in ('conflict_matching', 'conflict_divergent'):
        remote.write_bytes(content if mode == 'conflict_matching' else b'X' * len(content))
        fail('PreconditionFailed')
    assert not remote.exists()
    remote.write_bytes(content)
    if mode == 'uncertain_committed':
        fail('RequestTimeout')
    print(json.dumps(dict(VersionId=config.get('put_version', config['version']),
                          RawReceipt='RAW_SESSION_RECEIPT')))
    sys.exit()

if command == 'head-object':
    assert not flags
    if config.get('head_error'):
        fail(config['head_error'])
    if config.get('first_head_forbidden') and (root / 'calls').read_text() == 'head-object\n':
        fail('403')
    if not remote.exists():
        fail('403' if config.get('missing_is_forbidden') else '404')
else:
    assert command == 'get-object'
    assert flags == {'--if-match': '"opaque-etag"', '--version-id': config['version']}
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (path.parent.stat().st_mode & 0o777) == 0o700
    body = remote.read_bytes()
    path.write_bytes(b'X' * len(body) if config.get('get_corrupt') else body)

operation = 'head' if command == 'head-object' else 'get'
metadata = dict(ContentLength=config.get(operation + '_size', remote.stat().st_size),
                ETag=config.get(operation + '_etag', '"opaque-etag"'),
                ServerSideEncryption=config.get(operation + '_encryption', 'AES256'),
                RawReceipt='RAW_SESSION_RECEIPT')
version = config.get(operation + '_version', config['version'])
if version is not None:
    metadata['VersionId'] = version
print(json.dumps(metadata))
'''


class S3ArchiveStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.aws = self.root / 'aws'
        self.aws.write_text(f'#!{sys.executable}\n' + _FAKE_AWS, encoding='ascii')
        self.aws.chmod(0o700)
        self.archive = self.root / 'local.tar.gz'
        self.archive.write_bytes(_BODY)
        self.evidence = self.root / 'evidence.json'
        self.remote = self.root / 'object'
        self.configure()

    def configure(self, **overrides):
        config = dict(bucket=_BUCKET, owner=_OWNER, key=_KEY, version=_VERSION, sha256=_SHA256)
        config.update(overrides)
        (self.root / 'config.json').write_text(json.dumps(config))

    def publish(self, *, bucket=_BUCKET, prefix=_PREFIX, expected_bucket_owner=_OWNER,
                aws: Path | None = None):
        return publish(self.archive, bucket=bucket, prefix=prefix, evidence=self.evidence,
                       expected_bucket_owner=expected_bucket_owner,
                       aws=self.aws if aws is None else aws)

    def calls(self):
        return (self.root / 'calls').read_text().splitlines()

    def assert_verified(self, result):
        self.assertEqual(result, dict(bucket=_BUCKET, key=_KEY, sha256=_SHA256, size=len(_BODY),
                                      expected_bucket_owner=_OWNER,
                                      version_id=_VERSION, verified_at=result['verified_at'],
                                      evidence=str(self.evidence)))
        self.assertTrue(result['verified_at'].endswith('+00:00'))
        self.assertEqual(json.loads(self.evidence.read_text()),
                         dict(result, state='verified', server_side_encryption='AES256'))
        self.assertEqual(stat.S_IMODE(self.evidence.stat().st_mode), 0o600)
        self.assertEqual(self.remote.read_bytes(), _BODY)
        self.assertEqual(self.archive.read_bytes(), _BODY)
        self.assertFalse(list(self.root.glob('.s3-*')))

    def test_conditional_put_is_journaled_and_confirmed_with_complete_get(self):
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'get-object'])

    def test_current_cli_absence_allows_only_conditional_verified_upload(self):
        self.configure(current_cli_errors=True)
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'get-object'])

    def test_matching_existing_object_is_adopted_without_put(self):
        self.remote.write_bytes(_BODY)
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'get-object'])

    def test_existing_divergent_object_is_not_overwritten_even_with_same_size(self):
        body = b'X' * len(_BODY)
        self.remote.write_bytes(body)
        with self.assertRaisesRegex(ArchiveStoreError, 'SHA-256'):
            self.publish()
        self.assertEqual(self.calls(), ['head-object', 'get-object'])
        self.assertEqual(self.remote.read_bytes(), body)
        self.assertEqual(self.archive.read_bytes(), _BODY)
        self.assertFalse(self.evidence.exists())

    def test_lost_put_response_is_reconciled_without_retry(self):
        self.configure(put='uncertain_committed')
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'get-object'])

    def test_missing_after_uncertain_put_stays_pending_and_is_never_retried(self):
        self.configure(put='uncertain_absent')
        with self.assertRaisesRegex(ArchiveStoreError, 'not produce an observable object') as cm:
            self.publish()
        self.assertNotIn('RAW_SESSION_RECEIPT', str(cm.exception))
        pending = self.evidence.read_bytes()
        self.assertEqual(json.loads(pending)['state'], 'put_pending')
        self.assertNotIn(b'RAW_SESSION_RECEIPT', pending)
        self.assertFalse(self.remote.exists())
        self.configure()
        with self.assertRaisesRegex(ArchiveStoreError, 'no PUT retried'):
            self.publish()
        self.assertEqual(self.evidence.read_bytes(), pending)
        self.assertEqual(self.archive.read_bytes(), _BODY)
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'head-object'])
        # A subsequent explicit invocation may adopt a now-observable pending write.
        self.remote.write_bytes(_BODY)
        self.assert_verified(self.publish())
        self.assertEqual(self.calls()[-2:], ['head-object', 'get-object'])

    def test_unsupported_cli_does_not_fall_back_to_unconditional_put(self):
        self.configure(put='unsupported')
        with self.assertRaises(ArchiveStoreError):
            self.publish()
        self.assertFalse(self.remote.exists())
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object'])

    def test_conditional_race_can_adopt_only_matching_remote_bytes(self):
        self.configure(put='conflict_matching')
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'get-object'])

    def test_conditional_race_cannot_overwrite_or_adopt_divergent_remote_bytes(self):
        self.configure(put='conflict_divergent')
        with self.assertRaisesRegex(ArchiveStoreError, 'SHA-256'):
            self.publish()
        self.assertEqual(self.remote.read_bytes(), b'X' * len(_BODY))
        self.assertEqual(json.loads(self.evidence.read_text())['state'], 'put_pending')
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object', 'get-object'])

    def test_failed_full_get_keeps_private_download_and_pending_journal(self):
        self.configure(get_corrupt=True)
        with self.assertRaisesRegex(ArchiveStoreError, 'SHA-256'):
            self.publish()
        self.assertEqual(self.archive.read_bytes(), _BODY)
        self.assertEqual(json.loads(self.evidence.read_text())['state'], 'put_pending')
        [directory] = self.root.glob('.s3-readback.*')
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((directory / 'body').stat().st_mode), 0o600)

    def test_head_and_get_must_both_report_exact_encryption_size_and_version(self):
        self.remote.write_bytes(_BODY)
        for metadata in (dict(head_encryption='aws:kms'), dict(get_encryption='aws:kms'),
                         dict(head_version=None), dict(head_version='null'), dict(get_version=None),
                         dict(get_version='version-2'), dict(get_etag='"different"'),
                         dict(head_size=len(_BODY) + 1), dict(get_size=len(_BODY) + 1)):
            with self.subTest(metadata=metadata):
                self.configure(**metadata)
                with self.assertRaises(ArchiveStoreError):
                    self.publish()
                self.assertFalse(self.evidence.exists())
        self.assertNotIn('put-object', self.calls())

    def test_put_version_must_match_head_even_when_get_would_match_bytes(self):
        self.configure(put_version='another-version')
        with self.assertRaisesRegex(ArchiveStoreError, 'written version'):
            self.publish()
        self.assertEqual(self.calls(), ['head-object', 'put-object', 'head-object'])
        self.assertEqual(json.loads(self.evidence.read_text())['state'], 'put_pending')

    def test_forbidden_head_uses_complete_exact_key_listing_before_put(self):
        self.configure(missing_is_forbidden=True)
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'list-objects-v2', 'put-object',
                                        'head-object', 'get-object'])

    def test_positive_listing_can_only_be_adopted_via_head_and_full_get(self):
        self.remote.write_bytes(_BODY)
        self.configure(first_head_forbidden=True)
        self.assert_verified(self.publish())
        self.assertEqual(self.calls(), ['head-object', 'list-objects-v2', 'head-object', 'get-object'])

    def test_ambiguous_listing_or_wrong_bucket_never_permits_put(self):
        for listing in (dict(list_truncated=True, list_suffix='.different'), dict(list_bucket='wrong'),
                        dict(list_prefix='wrong'), dict(list_denied=True)):
            with self.subTest(listing=listing):
                self.configure(missing_is_forbidden=True, **listing)
                with self.assertRaises(ArchiveStoreError):
                    self.publish()
                self.assertFalse(self.remote.exists())
                self.assertFalse(self.evidence.exists())
        self.assertNotIn('put-object', self.calls())

    def test_verified_object_that_disappears_is_not_recreated(self):
        self.assert_verified(self.publish())
        self.remote.unlink()
        original = self.evidence.read_bytes()
        with self.assertRaisesRegex(ArchiveStoreError, 'no PUT retried'):
            self.publish()
        self.assertEqual(original, self.evidence.read_bytes())
        self.assertEqual(self.calls().count('put-object'), 1)

    def test_invalid_destination_relative_cli_and_oversize_archive_never_call_aws(self):
        for bucket in ('https://bucket.s3.amazonaws.com', 's3://bucket', '127.0.0.1'):
            with self.subTest(bucket=bucket), self.assertRaises(ArchiveStoreError):
                self.publish(bucket=bucket)
        for prefix in ('', '/cold', 'cold/', 'cold//production', 'cold/../production', 'cold/%2e%2e'):
            with self.subTest(prefix=prefix), self.assertRaises(ArchiveStoreError):
                self.publish(prefix=prefix)
        with self.assertRaises(ArchiveStoreError):
            self.publish(aws=Path('aws'))
        with self.assertRaises(ArchiveStoreError):
            self.publish(expected_bucket_owner='1234')
        with self.archive.open('wb') as file:
            file.truncate(1024 ** 3 + 1)
        with self.assertRaisesRegex(ArchiveStoreError, 'bounded regular archive'):
            self.publish()
        self.assertFalse(self.evidence.exists())
        self.assertFalse((self.root / 'calls').exists())
