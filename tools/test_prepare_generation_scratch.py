"""Offline tests for the scratch preflight's filesystem and mountinfo checks."""
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest


spec = spec_from_file_location(
    'prepare_generation_scratch', Path(__file__).with_name('prepare-generation-scratch.py')
)
if spec is None or spec.loader is None:
    raise ImportError('cannot load prepare-generation-scratch.py')
scratch = module_from_spec(spec)
sys.modules[spec.name] = scratch
spec.loader.exec_module(scratch)

XATTR = 'user.pnp_gleam_scratch_test'
BINDING = b'generation binding\n'
LEAF = 'canary'
DEVICE = '7:0'
MOUNT = '/mnt/pnp-data/pnp-gleam-scratch'
ROOT = f'{MOUNT}/{LEAF}'
HOST_MOUNTS = (
    '20 1 259:1 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p1 rw\n'
    '21 20 259:2 / /mnt/pnp-data rw,relatime - ext4 /dev/nvme1n1 rw\n'
)
APPROVED_MOUNT = f'22 21 {DEVICE} / {MOUNT} rw,nosuid,nodev,relatime - ext4 /dev/loop0 rw\n'


def identity_and_times(path):
    info = path.lstat()
    return (
        info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def xattrs(path):
    return {name: os.getxattr(path, name) for name in os.listxattr(path)}


class PrepareLeafTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixture = Path(tmp.name)
        self.parent = self.fixture / 'mount'
        self.parent.mkdir()
        self.fd = os.open(self.parent, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.root = self.parent / LEAF
        self.uid, self.gid = os.getuid(), os.getgid()

    def prepare(self, leaf=LEAF, binding=BINDING, *, check=False):
        return scratch.prepare_leaf(
            self.fd, leaf, binding, self.uid, self.gid, check=check, xattr=XATTR
        )

    def test_fresh_creation_is_private_bound_and_empty(self):
        self.assertEqual(self.prepare(), 'created')
        self.assertEqual(os.listdir(self.fd), [LEAF])
        info = self.root.lstat()
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        self.assertEqual((info.st_uid, info.st_gid), (self.uid, self.gid))
        self.assertEqual(os.getxattr(self.root, XATTR), BINDING)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_check_does_not_create(self):
        before = identity_and_times(self.parent)
        self.assertEqual(self.prepare(check=True), 'would_create')
        self.assertEqual(os.listdir(self.fd), [])
        self.assertEqual(identity_and_times(self.parent), before)

    def test_same_binding_retry_is_read_only_even_with_contents(self):
        self.assertEqual(self.prepare(), 'created')
        child = self.root / 'worker-output'
        child.write_bytes(b'retained scratch contents\n')
        root_before = identity_and_times(self.root)
        child_before = identity_and_times(child)
        parent_before = identity_and_times(self.parent)
        attrs_before = xattrs(self.root)
        self.assertEqual(attrs_before[XATTR], BINDING)
        for check in (False, True):
            with self.subTest(check=check):
                self.assertEqual(self.prepare(check=check), 'verified')
                self.assertEqual(identity_and_times(self.parent), parent_before)
                self.assertEqual(identity_and_times(self.root), root_before)
                self.assertEqual(identity_and_times(child), child_before)
                self.assertEqual(xattrs(self.root), attrs_before)
                self.assertEqual(list(self.root.iterdir()), [child])
                self.assertEqual(child.read_bytes(), b'retained scratch contents\n')

    def test_existing_unmarked_directory_is_not_adopted(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        before = identity_and_times(self.root), xattrs(self.root)
        self.assertNotIn(XATTR, before[1])
        with self.assertRaises(scratch.Refused):
            self.prepare()
        self.assertEqual((identity_and_times(self.root), xattrs(self.root)), before)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_different_binding_is_not_repaired(self):
        self.assertEqual(self.prepare(), 'created')
        before = identity_and_times(self.root), xattrs(self.root)
        with self.assertRaises(scratch.Refused):
            self.prepare(binding=b'another generation binding\n')
        self.assertEqual((identity_and_times(self.root), xattrs(self.root)), before)
        self.assertEqual(os.getxattr(self.root, XATTR), BINDING)

    def test_symlink_to_bound_directory_is_refused(self):
        self.assertEqual(self.prepare(), 'created')
        outside = self.fixture / 'outside'
        self.root.rename(outside)
        self.root.symlink_to(outside, target_is_directory=True)
        before = identity_and_times(outside), xattrs(outside)
        with self.assertRaises(scratch.Refused):
            self.prepare()
        self.assertEqual(self.root.readlink(), outside)
        self.assertEqual((identity_and_times(outside), xattrs(outside)), before)

    def test_traversal_and_non_basename_are_refused(self):
        outside = self.fixture / 'outside'
        for leaf in ('..', '../outside', f'./{LEAF}', f'{LEAF}/', str(outside)):
            with self.subTest(leaf=leaf):
                with self.assertRaises(scratch.Refused):
                    self.prepare(leaf=leaf)
                self.assertEqual(os.listdir(self.fd), [])
                self.assertFalse(outside.exists())


class MountInfoTest(unittest.TestCase):
    def check_layout(self, mounts):
        scratch.validate_mountinfo(HOST_MOUNTS + mounts, DEVICE, MOUNT, ROOT)

    def test_whole_rw_nosuid_nodev_ext4_mount(self):
        self.check_layout(APPROVED_MOUNT)

    def test_wrong_mount(self):
        for mount in (
            APPROVED_MOUNT.replace(MOUNT, '/mnt/elsewhere'),
            APPROVED_MOUNT.replace(DEVICE, '7:1'),
            APPROVED_MOUNT.replace(' - ext4 ', ' - xfs '),
            APPROVED_MOUNT.replace(f' / {MOUNT} ', f' /partial {MOUNT} '),
        ):
            with self.subTest(mount=mount), self.assertRaises(scratch.Refused):
                self.check_layout(mount)

    def test_other_mount_of_scratch_device(self):
        for alias in (
            f'23 21 {DEVICE} / /mnt/alias rw,nosuid,nodev - ext4 /dev/loop0 rw\n',
            f'23 21 {DEVICE} /{LEAF} /mnt/alias rw,nosuid,nodev - ext4 /dev/loop0 rw\n',
        ):
            with self.subTest(alias=alias), self.assertRaises(scratch.Refused):
                self.check_layout(APPROVED_MOUNT + alias)

    def test_mount_at_or_below_leaf(self):
        for target in (ROOT, f'{ROOT}/nested'):
            nested = f'23 22 0:42 / {target} rw,nosuid,nodev - tmpfs tmpfs rw\n'
            with self.subTest(target=target), self.assertRaises(scratch.Refused):
                self.check_layout(APPROVED_MOUNT + nested)

    def test_wrong_mount_flags(self):
        for mount in (
            APPROVED_MOUNT.replace('rw,nosuid,nodev', 'ro,nosuid,nodev'),
            APPROVED_MOUNT.replace(',nosuid', ''),
            APPROVED_MOUNT.replace(',nodev', ''),
            APPROVED_MOUNT.replace('/dev/loop0 rw', '/dev/loop0 ro'),
            APPROVED_MOUNT.replace('/dev/loop0 rw', '/dev/loop0 rw,prjquota'),
        ):
            with self.subTest(mount=mount), self.assertRaises(scratch.Refused):
                self.check_layout(mount)


if __name__ == '__main__':
    unittest.main()
