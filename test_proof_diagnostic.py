import array
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

import proof_diagnostic as diagnostic


class DiagnosticTests(unittest.TestCase):
    def test_requires_caps_on_unit_and_aggregate(self):
        with tempfile.TemporaryDirectory() as root:
            group = Path(root) / 'unit'
            group.mkdir()
            for directory in (group.parent, group):
                (directory / 'memory.max').write_text(str(diagnostic.MEMORY))
                (directory / 'memory.swap.max').write_text(str(diagnostic.SWAP))
            with patch.object(diagnostic, '_group', return_value=group):
                diagnostic._require_caps('unit')
                (group / 'memory.max').write_text(str(diagnostic.MEMORY + 1))
                with self.assertRaisesRegex(RuntimeError, 'memory.max'):
                    diagnostic._require_caps('unit')
                (group / 'memory.max').write_text(str(diagnostic.MEMORY))
                (group.parent / 'memory.swap.max').write_text('max')
                with self.assertRaisesRegex(RuntimeError, 'memory.swap.max'):
                    diagnostic._require_caps('unit')

    def test_gate_passes_cwd_environment_arguments_and_lock(self):
        address = 'pnp-diagnostic-test-' + uuid.uuid4().hex
        with (tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryFile() as lock,
              tempfile.TemporaryFile() as stderr, socket.socket(socket.AF_UNIX) as listener):
            listener.bind('\0' + address)
            listener.listen()
            listener.settimeout(5)
            lock.write(b'lock contents')
            lock.seek(0)
            code = (
                'import os, sys; '
                'assert os.getcwd() == os.environ["TEST_CWD"]; '
                'assert sys.argv[1] == "literal $ % argument"; '
                'assert any(os.stat("/proc/self/fd/" + fd).st_ino == int(os.environ["TEST_INODE"]) '
                '           for fd in os.listdir("/proc/self/fd") if fd not in ("0", "1", "2") '
                '           and os.path.exists("/proc/self/fd/" + fd)); '
                'print("diagnostic stderr intact", file=sys.stderr); '
                'sys.exit(37)'
            )
            env = {'TEST_CWD': cwd, 'TEST_INODE': str(os.fstat(lock.fileno()).st_ino)}
            request = json.dumps([cwd, env, [sys.executable, '-c', code, 'literal $ % argument']]).encode() + b'\n'
            done = threading.Event()

            invocation = 'b' * 32

            def send_request():
                with listener.accept()[0] as control:
                    with control.makefile('rb') as hello:
                        self.assertEqual(hello.readline(), invocation.encode() + b'\n')
                    descriptors = array.array('i', [lock.fileno(), stderr.fileno()])
                    control.sendmsg([b'B'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)])
                    control.sendall(request)
                    done.wait(5)

            sender = threading.Thread(target=send_request)
            sender.start()
            try:
                with patch.object(diagnostic, '_require_caps'), patch.dict(os.environ, INVOCATION_ID=invocation):
                    self.assertEqual(diagnostic._gate('unit', address, os.getpid()), 37)
                stderr.seek(0)
                self.assertEqual(stderr.read(), b'diagnostic stderr intact\n')
            finally:
                done.set()
                sender.join()

    def test_disconnected_caller_does_not_start_child(self):
        parent, control = socket.socketpair()
        with control, patch.object(diagnostic.subprocess, 'Popen') as popen:
            parent.close()
            self.assertEqual(diagnostic._run_child(control, 9, '/', {}, ['unused']), 125)
            popen.assert_not_called()

    def test_live_child_relinquishes_service_on_caller_disconnect(self):
        caller, control = socket.socketpair()
        with caller, control, tempfile.TemporaryFile() as lock:
            child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'])
            try:
                def spawn(*_args, **_kwargs):
                    caller.close()
                    return child

                with patch.object(diagnostic.subprocess, 'Popen', side_effect=spawn):
                    self.assertEqual(diagnostic._run_child(control, lock.fileno(), '/', {}, ['unused']), 125)
                    self.assertIsNone(child.poll())  # systemd, not the gate, stops the cgroup
            finally:
                child.kill()
                child.wait()


if __name__ == '__main__':
    unittest.main()
