from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from ops import gleam_boot as boot


_CREDENTIAL = 'LoadCredential="omp-broker:/private/credential-path-not-opened"'
_DESK_START = (
    r'ExecStart="/nix/store/bash/bin/bash" "-c" "exec \"$$@\"" "bash" '
    '"/mnt/pnp-data/ship/proof-runtime" "desk-owner" "/mnt/pnp-data/desk" "serve"'
)
_WORKER_START = (
    r'ExecStart="/nix/store/bash/bin/bash" "-c" "exec \"$$@\"" "bash" '
    '"/mnt/pnp-data/ship/proof-runtime" "serve-managed" "/mnt/pnp-data/worker" '
    '"canary" "/mnt/pnp-data/registry" "/mnt/pnp-data/config"'
)
_REPAIR_START = 'ExecStart=/path/bin/python3 -u repair_inbox.py watch'


def _fixture():
    fragments = {
        boot.DESK: (
            '[Service]\nType=exec\nRestart=on-failure\nRestartSec=3s\nKillMode=mixed\n'
            'RuntimeDirectory="desk-owner"\nRuntimeDirectoryMode=0700\nWorkingDirectory=/mnt/pnp-data/desk\n'
            'Environment="PATH=/somewhere/bin" "ERL_FLAGS=+S 2:2" GH_PROMPT_DISABLED=1\n'
            f'ExecStart=\n{_DESK_START}\n'
        ),
        boot.WORKER: (
            ' [Service]\nRestart=on-failure\nRestartSec=5s\nUMask=0077\nWorkingDirectory=/mnt/pnp-data/worker\n'
            'Environment=PATH=/somewhere/bin "ERL_FLAGS=+S 2:2" HOME=/home/operator\n'
            'Environment=PNP_BWRAP=/bin/bwrap PNP_OMP_NODE_MODULES=/somewhere/modules '
            'OMP_AUTH_BROKER_URL=http://127.0.0.1:14625\n'
            f'{_CREDENTIAL}\n{_WORKER_START}\n'
        ),
        boot.FEED: (
            '[Service]\nUMask=0077\nTimeoutStartSec=30s\nEnvironment=PATH=/somewhere/bin\n'
            'ExecStart=/path/bin/python3.12 -B /mnt/pnp-data/refresh-stop.py\n'
        ),
        boot.TIMER: '[Timer]\nOnActiveSec=1s\nOnUnitActiveSec=40s\nAccuracySec=1s\nRemainAfterElapse=no\n',
        boot.REPAIR: (
            '[Service]\nType=simple\nRestart=on-failure\nRestartSec=5s\nTimeoutStopSec=15s\nKillMode=control-group\n'
            f'WorkingDirectory={Path.home() / "src/pnp"}\nEnvironment=PATH=/somewhere/bin OMP_PROFILE=ops\n'
            f'ExecStart=\n{_REPAIR_START}\n'
        ),
    }
    return {name: f'{boot._TRANSIENT_HEADER}\n[Unit]\nDescription=Approved unit\n\n{body}'
            for name, body in fragments.items()}


class GleamBoot(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        work = Path(fixture.name)
        runtime = work / 'runtime'
        self.source = runtime / 'systemd' / 'transient'
        self.source.mkdir(parents=True)
        self.stage = work / 'bundle'
        runtime_env = patch.dict('os.environ', {'XDG_RUNTIME_DIR': str(runtime)})
        runtime_env.start()
        self.addCleanup(runtime_env.stop)
        self.fragments = _fixture()
        for name, body in self.fragments.items():
            (self.source / name).write_text(body)

    def _assert_rejected(self, destination=None):
        err, out = StringIO(), StringIO()
        with redirect_stderr(err), redirect_stdout(out), self.assertRaises(SystemExit) as failure:
            boot.main([str(destination or self.stage)])
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(out.getvalue(), '')
        self.assertNotIn('DO_NOT_DISCLOSE', err.getvalue())

    def test_preserves_approved_units_and_gates_cold_start(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(boot.main([str(self.stage)]), 0)
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o700)
        bundle = {p.name: p.read_text() for p in self.stage.iterdir()}
        self.assertEqual(bundle.keys(), self.fragments.keys() | {boot.TARGET})
        for name in bundle:
            self.assertEqual(stat.S_IMODE((self.stage / name).stat().st_mode), 0o600)
        for name, original in self.fragments.items():
            self.assertEqual((self.source / name).read_text(), original)

        self.assertIn(f'After={boot.FEED}\n', bundle[boot.DESK])
        self.assertIn('test -f %t/pnp-gleam-accepted-stop-feed.ready', bundle[boot.DESK])
        self.assertNotIn('Requires=', bundle[boot.DESK])
        self.assertNotIn('Wants=', bundle[boot.DESK])
        self.assertIn(_DESK_START + '\n', bundle[boot.DESK])
        self.assertIn(_WORKER_START + '\n', bundle[boot.WORKER])
        self.assertIn(_CREDENTIAL + '\n', bundle[boot.WORKER])
        self.assertIn('/dev/tcp/127.0.0.1/14625', bundle[boot.WORKER])
        self.assertIn('mountpoint -q -- /mnt/pnp-data/pnp-gleam-scratch', bundle[boot.WORKER])
        self.assertNotIn(boot.DESK, bundle[boot.WORKER])
        self.assertIn('Type=oneshot\n', bundle[boot.FEED])
        self.assertIn('rm -f -- %t/pnp-gleam-accepted-stop-feed.ready', bundle[boot.FEED])
        self.assertIn('ExecStartPost=/run/current-system/sw/bin/touch -- %t/pnp-gleam-accepted-stop-feed.ready',
                      bundle[boot.FEED])
        self.assertIn(f'Unit={boot.FEED}\n', bundle[boot.TIMER])
        self.assertIn('OnUnitActiveSec=40s\n', bundle[boot.TIMER])
        self.assertIn(_REPAIR_START + '\n', bundle[boot.REPAIR])
        self.assertIn('WantedBy=default.target\n', bundle[boot.TARGET])
        wants, = (line.removeprefix('Wants=').split() for line in bundle[boot.TARGET].splitlines()
                  if line.startswith('Wants='))
        self.assertCountEqual(wants, self.fragments)

    def test_rejects_unsupported_secret_or_wrong_fragment_without_staging(self):
        bad_assignments = (
            ('SetCredential=token:DO_NOT_DISCLOSE', boot.WORKER),
            ('SetCredentialEncrypted=token:DO_NOT_DISCLOSE', boot.WORKER),
            ('LoadCredentialEncrypted=token:/DO_NOT_DISCLOSE', boot.WORKER),
            ('EnvironmentFile=/DO_NOT_DISCLOSE', boot.DESK),
            ('Environment=DO_NOT_DISCLOSE=token', boot.WORKER),
            ('Environment="PATH=x"BAD=DO_NOT_DISCLOSE', boot.DESK),
            ('Environment="G-H=DO_NOT_DISCLOSE"', boot.DESK),
            ('Environment=PATH=DO_NOT_DISCLOSE', boot.FEED),
            ('Environment="PATH=DO_NOT_DISCLOSE', boot.FEED),
            ('Environment=PATH=continued\\\nDO_NOT_DISCLOSE', boot.DESK),
            ('Unit=DO_NOT_DISCLOSE.service', boot.TIMER),
        )
        bad = [(name, self.fragments[name] + value + '\n') for value, name in bad_assignments]
        bad += [
            (boot.DESK, self.fragments[boot.WORKER]),
            (boot.WORKER, self.fragments[boot.WORKER].replace(_CREDENTIAL, 'LoadCredential=omp-broker:DO_NOT_DISCLOSE')),
            (boot.WORKER, self.fragments[boot.WORKER].replace('127.0.0.1:14625', 'DO_NOT_DISCLOSE')),
            (boot.REPAIR, self.fragments[boot.REPAIR].replace(_REPAIR_START, _REPAIR_START + ' DO_NOT_DISCLOSE')),
            (boot.FEED, self.fragments[boot.FEED].split('ExecStart=')[0]),
        ]
        for n, (name, fragment) in enumerate(bad):
            with self.subTest(case=n, unit=name):
                path = self.source / name
                path.write_text(fragment)
                try:
                    self._assert_rejected()
                    self.assertFalse(self.stage.exists())
                finally:
                    path.write_text(self.fragments[name])

    def test_rejects_missing_and_symlinked_fragments(self):
        missing = self.source / boot.DESK
        missing.unlink()
        self._assert_rejected()
        fixture = self.stage.parent / 'fixture'
        fixture.write_text(self.fragments[boot.DESK])
        missing.symlink_to(fixture)
        self._assert_rejected()
        self.assertFalse(self.stage.exists())

    def test_does_not_replace_existing_or_stage_in_live_unit_paths(self):
        self.stage.mkdir()
        existing = self.stage / boot.DESK
        existing.write_text('leave alone')
        self._assert_rejected()
        self.assertEqual(existing.read_text(), 'leave alone')
        self.assertEqual(set(self.stage.iterdir()), {existing})

        systemd = self.source.parent
        systemd.chmod(0o700)
        forbidden = systemd / 'user'
        self._assert_rejected(forbidden)
        self.assertFalse(forbidden.exists())
