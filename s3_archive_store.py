"""Publish SHA-256-addressed archives to an independently approved private S3 bucket."""
from base64 import b64encode
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


_MAX_ARCHIVE = 1024 ** 3
_MAX_EVIDENCE = 8192
_READ_SIZE = 1024 ** 2
_ENCRYPTION = 'AES256'
_BUCKET_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?')
_PREFIX_PART = re.compile(r'[A-Za-z0-9._~-]+')
_ETAG = re.compile(r'"[!#-\[\]-~]{1,128}"')
_HEAD_ERROR = re.compile(
    rb'^(?:aws: \[ERROR\]: )?An error occurred \(([A-Za-z0-9]+)\) when calling the HeadObject operation'
    rb'(?: \(reached max retries: [0-9]+\))?:', re.M)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ArchiveStoreError(RuntimeError):
    """Publication did not produce verified readback evidence."""


class _HeadForbidden(ArchiveStoreError):
    pass


def _destination(bucket, prefix, owner):
    if (not isinstance(bucket, str) or not 3 <= len(bucket) <= 63
            or not all(_BUCKET_LABEL.fullmatch(part) for part in bucket.split('.'))
            or re.fullmatch(r'[0-9]+(?:\.[0-9]+){3}', bucket)
            or bucket.startswith(('xn--', 'sthree-', 'amzn-s3-demo-'))
            or bucket.endswith(('-s3alias', '--ol-s3', '.mrap', '--x-s3', '--table-s3'))):
        raise ArchiveStoreError('expected a canonical general-purpose S3 bucket name')
    if (not isinstance(prefix, str) or len(prefix) + len('/sha256/') + 64 > 1024
            or not all(_PREFIX_PART.fullmatch(part) and part not in ('.', '..')
                       for part in prefix.split('/'))):
        raise ArchiveStoreError('expected a canonical nonempty S3 key prefix')
    if not isinstance(owner, str) or not re.fullmatch(r'[0-9]{12}', owner):
        raise ArchiveStoreError('expected a 12-digit S3 bucket owner account ID')


def _fingerprint(meta):
    return meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns


def _digest(path, *, limit):
    with os.fdopen(os.open(path, _FILE_FLAGS), 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
            raise ArchiveStoreError('expected a bounded regular archive file')
        digest = hashlib.sha256()
        size = 0
        while chunk := stream.read(min(_READ_SIZE, limit - size + 1)):
            size += len(chunk)
            if size > limit:
                raise ArchiveStoreError('archive body exceeded its size bound')
            digest.update(chunk)
        fingerprint = _fingerprint(meta)
        if size != meta.st_size or _fingerprint(os.fstat(stream.fileno())) != fingerprint:
            raise ArchiveStoreError('archive file changed during hashing')
        return digest.hexdigest(), size, fingerprint


def _json(data):
    try:
        result = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return result if isinstance(result, dict) else None


def _request(aws, action, *args):
    env = os.environ.copy()
    env.update(AWS_PAGER='', AWS_CLI_AUTO_PROMPT='off', AWS_RETRY_MODE='standard',
               AWS_MAX_ATTEMPTS='1', AWS_IGNORE_CONFIGURED_ENDPOINT_URLS='true')
    try:
        reply = subprocess.run([str(aws), '--output', 'json', '--color', 'off',
                                's3api', action, *args], env=env,
                               stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=1800, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ArchiveStoreError(f'S3 {action} could not complete') from None
    if reply.returncode:
        if action == 'head-object' and reply.returncode in (254, 255):
            error = _HEAD_ERROR.search(reply.stderr)
            if error and error[1] in (b'404', b'NotFound', b'NoSuchKey'):
                return None
            if error and error[1] in (b'403', b'AccessDenied', b'Forbidden'):
                raise _HeadForbidden('S3 head-object was denied')
        # The CLI can include session material in diagnostics. Never propagate it.
        raise ArchiveStoreError(f'S3 {action} did not succeed')
    response = _json(reply.stdout)
    if response is None:
        raise ArchiveStoreError(f'S3 {action} returned invalid metadata')
    return response


def _initial_head(aws, bucket, key, bucket_target):
    target = (*bucket_target, '--key', key)
    try:
        return _request(aws, 'head-object', *target)
    except _HeadForbidden:
        # Prefix-scoped ListBucket may not give HEAD permission to reveal absence.
        listing = _request(aws, 'list-objects-v2', *bucket_target, '--prefix', key,
                           '--max-keys', '1', '--no-paginate')
        if (listing is not None and listing.get('Name') == bucket
                and listing.get('Prefix') == key and listing.get('IsTruncated') is False):
            objects = listing.get('Contents', [])
            count = listing.get('KeyCount')
            if (isinstance(objects, list) and type(count) is int and count == len(objects) <= 1
                    and all(isinstance(item, dict) and isinstance(item.get('Key'), str)
                            and item['Key'].startswith(key) for item in objects)):
                if not any(item['Key'] == key for item in objects):
                    return None
                # A positive listing is never permission to PUT. Retry HEAD only
                # to accommodate an object created between the two requests.
                head = _request(aws, 'head-object', *target)
                if head is not None:
                    return head
        raise ArchiveStoreError('S3 could not establish exact object absence') from None


def _version(response):
    if 'VersionId' not in response:
        return None
    version = response['VersionId']
    if (not isinstance(version, str) or not version or not version.isascii()
            or len(version) > 1024 or not all('!' <= c <= '~' for c in version)):
        raise ArchiveStoreError('S3 returned an invalid version identifier')
    return version


def _metadata(response, size):
    if type(response.get('ContentLength')) is not int or response['ContentLength'] != size:
        raise ArchiveStoreError('S3 object size does not match the archive')
    if response.get('ServerSideEncryption') != _ENCRYPTION:
        raise ArchiveStoreError('S3 object does not have the required AES256 encryption')
    etag = response.get('ETag')
    if not isinstance(etag, str) or not _ETAG.fullmatch(etag):
        raise ArchiveStoreError('S3 returned an invalid ETag')
    version = _version(response)
    if version is None or version == 'null':
        raise ArchiveStoreError('S3 object does not have a version ID')
    return etag, version


def _previous(dirfd, name, identity):
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dirfd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_mode & 0o077 or meta.st_nlink != 1 or meta.st_size > _MAX_EVIDENCE):
            raise ArchiveStoreError('S3 evidence must be an owner-private regular file')
        record = _json(stream.read(_MAX_EVIDENCE + 1))
    if (record is None or record.get('state') not in ('put_pending', 'verified')
            or any(record.get(k) != v for k, v in identity.items())):
        raise ArchiveStoreError('existing S3 evidence does not describe this archive')
    return record['state']


def _journal(path, dirfd, record):
    fd, name = tempfile.mkstemp(prefix='.s3-evidence.', dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            json.dump(record, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp.name, path.name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        os.fsync(dirfd)
    finally:
        tmp.unlink(missing_ok=True)


def publish(archive: Path, *, bucket: str, prefix: str, aws: Path, evidence: Path,
            expected_bucket_owner: str) -> dict:
    """Publish once conditionally or adopt after full GET verification; never delete the source.

    Bucket privacy is a provisioning prerequisite, not inferable from object metadata.
    A versioned bucket is required. The evidence parent must already exist and be
    owner-controlled. Failed readback can leave a private .s3-readback.* directory.
    """
    if not aws.is_absolute():
        raise ArchiveStoreError('AWS CLI path must be absolute')
    _destination(bucket, prefix, expected_bucket_owner)
    archive = archive.absolute()
    evidence = evidence.absolute()
    sha256, size, source = _digest(archive, limit=_MAX_ARCHIVE)
    key = f'{prefix}/sha256/{sha256}'
    identity = dict(bucket=bucket, expected_bucket_owner=expected_bucket_owner,
                    key=key, sha256=sha256, size=size)
    bucket_target = ('--bucket', bucket, '--expected-bucket-owner', expected_bucket_owner)
    target = (*bucket_target, '--key', key)
    dirfd = os.open(evidence.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(dirfd)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
            raise ArchiveStoreError('S3 evidence directory must be owner-controlled')
        fcntl.flock(dirfd, fcntl.LOCK_EX)
        previous = _previous(dirfd, evidence.name, identity)
        if previous is None:
            head = _initial_head(aws, bucket, key, bucket_target)
        else:
            head = _request(aws, 'head-object', *target)
            if head is None:
                raise ArchiveStoreError('journaled S3 object is not observable; no PUT retried')
        put_version = None
        if head is None:
            _journal(evidence, dirfd, dict(identity, state='put_pending'))
            # Do not fall back to an unconditional PUT on an older CLI. The supplied
            # checksum makes even a concurrent source mutation fail S3 validation.
            try:
                put = _request(aws, 'put-object', *target, '--body', str(archive),
                               '--if-none-match', '*', '--content-length', str(size),
                               '--server-side-encryption', _ENCRYPTION, '--checksum-sha256',
                               b64encode(bytes.fromhex(sha256)).decode('ascii'))
                if put is not None:
                    put_version = _version(put)
            except ArchiveStoreError:
                # A failed/timeout reply (or precondition conflict) does not say whether
                # there is now a valid object. Never retry the write in this invocation.
                pass
            head = _request(aws, 'head-object', *target)
            if head is None:
                raise ArchiveStoreError('conditional S3 PUT did not produce an observable object')

        observed = _metadata(head, size)
        if put_version is not None and observed[1] != put_version:
            raise ArchiveStoreError('S3 HEAD version differs from the written version')
        directory = Path(tempfile.mkdtemp(prefix='.s3-readback.', dir=evidence.parent))
        download = directory / 'body'
        fd = os.open(download, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        # Pin the immutable version and still require the HEAD and GET metadata to agree.
        get = _request(aws, 'get-object', *target, '--version-id', observed[1],
                       '--if-match', observed[0], str(download))
        if get is None or _metadata(get, size) != observed:
            raise ArchiveStoreError('S3 HEAD and GET describe different objects')
        got_sha256, got_size, _ = _digest(download, limit=size)
        if (got_sha256, got_size) != (sha256, size):
            raise ArchiveStoreError('S3 GET body does not match the archive SHA-256 and size')
        if _fingerprint(archive.stat(follow_symlinks=False)) != source:
            raise ArchiveStoreError('local archive changed before S3 verification completed')
        result = dict(identity, version_id=observed[1],
                      verified_at=datetime.now(timezone.utc).isoformat(), evidence=str(evidence))
        _journal(evidence, dirfd, dict(result, state='verified', server_side_encryption=_ENCRYPTION))
        download.unlink()
        directory.rmdir()
        return result
    finally:
        os.close(dirfd)
