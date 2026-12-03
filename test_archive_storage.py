import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import archive_storage as storage


def _row(path, mount_id, device, uuid='filesystem-a'):
    return {'target': str(path), 'uuid': uuid,
            'maj:min': f'{os.major(device)}:{os.minor(device)}', 'id': mount_id}


def _output(*rows):
    return json.dumps({'filesystems': list(rows)}).encode()


class ArchiveStorageTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.work = self.root / 'work'
        self.archive = self.root / 'archive'
        self.extra = self.root / 'extra'
        for path in (self.work, self.archive, self.extra):
            path.mkdir()

    def _actual_identity(self, path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            info = Path(f'/proc/self/fdinfo/{fd}').read_text()
            mount_id = next(int(line.split()[1]) for line in info.splitlines() if line.startswith('mnt_id:'))
            return mount_id, os.fstat(fd).st_dev
        finally:
            os.close(fd)

    def test_exact_mount_uuid_and_descriptor_identity(self):
        mount_id, device = self._actual_identity(self.archive)
        row = _row(self.archive, mount_id, device)
        with patch.object(storage, '_findmnt_output', return_value=_output(row)):
            mount = storage.archive_mount(self.archive, 'filesystem-a')
            self.assertEqual(mount, storage.Mount(self.archive, 'filesystem-a', device, mount_id))
            storage.require_current(mount)
            stats = os.statvfs(self.archive)
            # The production sampler uses the bound descriptor and fragment size.
            with patch.object(storage.os, 'fstatvfs', return_value=stats):
                self.assertEqual(storage.available_bytes(mount), stats.f_bavail * stats.f_frsize)
            with self.assertRaises(ValueError):
                storage.archive_mount(self.archive, 'another-uuid')
        for changed in ({**row, 'id': mount_id + 1}, {**row, 'uuid': 'another-uuid'},
                        {**row, 'maj:min': f'{os.major(device)}:{os.minor(device) + 1}'}):
            with self.subTest(changed=changed), patch.object(storage, '_findmnt_output', return_value=_output(changed)):
                with self.assertRaises(ValueError):
                    storage.require_current(mount)
        with patch.object(storage, '_findmnt_output', return_value=_output({**row, 'id': mount_id + 1})):
            with self.assertRaisesRegex(ValueError, 'opened directory disagrees'):
                storage.archive_mount(self.archive, 'filesystem-a')

    def test_rejects_missing_ambiguous_fallback_and_symlink_paths(self):
        mount_id, device = self._actual_identity(self.archive)
        row = _row(self.archive, mount_id, device)
        for output in (_output(), _output(row, row), _output({**row, 'target': '/'}),
                       _output({**row, 'uuid': None})):
            with self.subTest(output=output), patch.object(storage, '_findmnt_output', return_value=output):
                with self.assertRaises(ValueError):
                    storage.archive_mount(self.archive, 'filesystem-a')
        with self.assertRaises(ValueError):
            storage.archive_mount(Path('/'), 'filesystem-a')
        with self.assertRaises(ValueError):
            storage.archive_mount(self.archive, '')
        link = self.root / 'link'
        link.symlink_to(self.archive, target_is_directory=True)
        (self.archive / 'inner').mkdir()
        for path in (link, link / 'inner'):
            with patch.object(storage, '_findmnt_output', return_value=_output(_row(path, mount_id, device))):
                with self.assertRaises(OSError):
                    storage.archive_mount(path, 'filesystem-a')

    def _sampling_fixtures(self):
        source = storage.Mount(self.root, 'work-uuid', os.makedev(9, 1), 10)
        archive = storage.Mount(self.archive, 'archive-uuid', os.makedev(9, 2), 11)
        extra = storage.Mount(self.extra, 'extra-uuid', os.makedev(9, 3), 12)
        mounts = {mount.path: mount for mount in (source, archive, extra)}

        def findmnt(path, option):
            if option == '--target' and path == self.work:
                mount = source
            else:
                self.assertEqual(option, '--mountpoint')
                mount = mounts[path]
            return _output(_row(mount.path, mount.mount_id, mount.device, mount.uuid))

        def stats(fd):
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            scale = {self.work: 1, self.archive: 2, self.extra: 3}[path]
            return SimpleNamespace(f_frsize=512, f_bsize=4096, f_blocks=11 * scale,
                                   f_bfree=5 * scale, f_bavail=3 * scale,
                                   f_files=29 * scale, f_ffree=13 * scale, f_favail=7 * scale)

        for mocked in (patch.object(storage, '_findmnt_output', side_effect=findmnt),
                       patch.object(storage, '_require_fd'),
                       patch.object(storage.os, 'fstatvfs', side_effect=stats)):
            mocked.start()
            self.addCleanup(mocked.stop)

        return archive

    def _history(self):
        return [json.loads(line) for line in (self.work / storage.HISTORY_NAME).read_bytes().splitlines()]

    def test_records_bound_filesystem_byte_and_inode_accounting(self):
        archive = self._sampling_fixtures()
        storage.record_storage(self.work, archive, now=100, extra_mounts=(self.extra, self.extra))
        expected = []
        for path, uuid, scale in ((self.root, 'work-uuid', 1), (self.archive, 'archive-uuid', 2),
                                  (self.extra, 'extra-uuid', 3)):
            expected.append(dict(timestamp=100, uuid=uuid, mountpoint=str(path), bytes_total=11 * 512 * scale,
                                 bytes_free=5 * 512 * scale, bytes_available=3 * 512 * scale,
                                 inodes_total=29 * scale, inodes_free=13 * scale, inodes_available=7 * scale))
        self.assertEqual(self._history(), expected)
        self.assertEqual((self.work / storage.HISTORY_NAME).stat().st_mode & 0o777, 0o600)

    def test_root_only_history_attests_uuid_and_keeps_archive_guard(self):
        mount_id, device = self._actual_identity(Path('/'))
        root = _row(Path('/'), mount_id, device, 'root-uuid')
        stats = SimpleNamespace(f_frsize=512, f_bsize=4096, f_blocks=100, f_bfree=40, f_bavail=30,
                                f_files=200, f_ffree=90, f_favail=80)
        with patch.object(storage, '_findmnt_output', return_value=_output(root)) as findmnt, \
                patch.object(storage.os, 'fstatvfs', return_value=stats):
            storage.record_storage(self.work, None, now=100, root_uuid='root-uuid')
            self.assertEqual(self._history(), [
                dict(timestamp=100, uuid='root-uuid', mountpoint='/', bytes_total=51200,
                     bytes_free=20480, bytes_available=15360, inodes_total=200,
                     inodes_free=90, inodes_available=80)])
            before = (self.work / storage.HISTORY_NAME).read_bytes()
            findmnt.return_value = _output(dict(root, uuid='wrong-uuid'))
            with self.assertRaisesRegex(ValueError, 'root-only storage UUID'):
                storage.record_storage(self.work, None, now=101, root_uuid='root-uuid')
            self.assertEqual((self.work / storage.HISTORY_NAME).read_bytes(), before)
            with self.assertRaisesRegex(ValueError, 'non-root'):
                storage.archive_mount(Path('/'), 'root-uuid')

    def test_trims_age_and_rows_and_retains_uuid_across_mountpoints(self):
        archive = self._sampling_fixtures()
        with patch.object(storage, '_HISTORY_AGE', 10), patch.object(storage, '_HISTORY_ROWS', 5):
            storage.record_storage(self.work, archive, now=100)
            storage.record_storage(self.work, archive, now=105)
            # Simulate the same archive having previously been sampled at another path.
            history = self.work / storage.HISTORY_NAME
            rows = self._history()
            rows[-1]['mountpoint'] = str(self.root / 'old-archive')
            history.write_bytes(b''.join(map(storage._encode, rows)))
            storage.record_storage(self.work, archive, now=111, extra_mounts=(self.extra,))
            self.assertEqual([row['timestamp'] for row in self._history()], [105, 105, 111, 111, 111])
            archives = [row['mountpoint'] for row in self._history() if row['uuid'] == archive.uuid]
            self.assertEqual(archives, [str(self.root / 'old-archive'), str(self.archive)])
            storage.record_storage(self.work, archive, now=112, extra_mounts=(self.extra,))
            self.assertEqual([row['timestamp'] for row in self._history()], [111, 111, 112, 112, 112])

    def test_trims_to_byte_budget(self):
        archive = self._sampling_fixtures()
        storage.record_storage(self.work, archive, now=100)
        target = self.work / storage.HISTORY_NAME
        byte_budget = target.stat().st_size
        with patch.object(storage, '_HISTORY_BYTES', byte_budget):
            storage.record_storage(self.work, archive, now=101)
        self.assertEqual(target.stat().st_size, byte_budget)
        self.assertEqual([row['timestamp'] for row in self._history()], [101, 101])

    def test_rejects_unsafe_history_and_does_not_publish_partial_sample(self):
        archive = self._sampling_fixtures()
        target = self.work / storage.HISTORY_NAME
        foreign = self.root / 'unrelated'
        foreign.write_text('untouched')
        target.symlink_to(foreign)
        with self.assertRaises(OSError):
            storage.record_storage(self.work, archive, now=100)
        self.assertEqual(foreign.read_text(), 'untouched')
        target.unlink()
        storage.record_storage(self.work, archive, now=100)
        before = target.read_bytes()
        stats = storage.os.fstatvfs

        def fail_on_archive(fd):
            if Path(os.readlink(f'/proc/self/fd/{fd}')) == self.archive:
                raise OSError('sampling failed')
            return stats(fd)

        with patch.object(storage.os, 'fstatvfs', side_effect=fail_on_archive):
            with self.assertRaisesRegex(OSError, 'sampling failed'):
                storage.record_storage(self.work, archive, now=101)
        self.assertEqual(target.read_bytes(), before)
        target.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'owner-private'):
            storage.record_storage(self.work, archive, now=102)
