import socket
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import workspace_archive as archive


class RootVisibility(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.paths = (self.work / 'runs/run-1', self.work / 'verify/lifecycle/run-1')
        for path in self.paths:
            path.mkdir(parents=True)
        self.root_patch = patch.object(archive, 'VISIBILITY_WORK', self.work)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.peer = MagicMock()
        self.peer.getsockopt.return_value = struct.pack('3i', 123, 0, 0)
        self.peer.recv.side_effect = [b'clear\n', b'']
        self.factory = MagicMock()
        self.factory.return_value.__enter__.return_value = self.peer
        original = Path.lstat

        def metadata(path):
            if path == archive.VISIBILITY_SOCKET:
                return SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=0)
            if path == archive.VISIBILITY_SOCKET.parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
            return original(path)

        self.metadata = metadata

    def verdict(self):
        with patch.object(Path, 'lstat', self.metadata), patch.object(archive.socket, 'socket', self.factory):
            return archive._root_visibility(self.paths)

    def test_root_clear_is_bound_to_exact_two_canonical_paths(self):
        self.assertEqual(self.verdict(), 'clear')
        self.peer.sendall.assert_called_once_with(b'run-1\n')
        self.peer.shutdown.assert_called_once_with(socket.SHUT_WR)
        self.paths = (self.paths[0], self.paths[1].with_name('different'))
        self.factory.reset_mock()
        self.assertEqual(self.verdict(), 'unknown')
        self.factory.assert_not_called()

    def test_nonroot_peer_cannot_clear_custody(self):
        self.peer.getsockopt.return_value = struct.pack('3i', 123, 1001, 100)
        self.assertEqual(self.verdict(), 'unknown')
        self.peer.sendall.assert_not_called()

    def test_busy_unknown_invalid_extra_bytes_and_disconnect_fail_closed(self):
        for chunks, expected in (([b'busy\n', b''], 'busy'), ([b'unknown\n', b''], 'unknown'),
                                 ([b'invalid\n', b''], 'unknown'), ([b'clear\nextra', b''], 'unknown'),
                                 ([b''], 'unknown'), ([b'x' * 33], 'unknown')):
            with self.subTest(chunks=chunks):
                self.peer.recv.side_effect = chunks
                self.assertEqual(self.verdict(), expected)
        self.peer.recv.side_effect = TimeoutError()
        self.assertEqual(self.verdict(), 'unknown')

    def test_absent_or_user_owned_socket_never_clears(self):
        with patch.object(Path, 'lstat', side_effect=FileNotFoundError()):
            self.assertEqual(archive._root_visibility(self.paths), 'unknown')
        original = self.metadata

        def user_socket(path):
            result = original(path)
            if path == archive.VISIBILITY_SOCKET:
                return SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=1001)
            return result

        self.metadata = user_socket
        self.assertEqual(self.verdict(), 'unknown')
        self.factory.assert_not_called()
