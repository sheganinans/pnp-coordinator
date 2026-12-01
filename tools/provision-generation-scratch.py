#!/nix/store/d69yn2v7lzyh29rykj0ldnih67xps5s0-python3-3.12.13/bin/python3.12 -ISB
"""Delegated EC2 entrypoint: create one fresh ace-owned scratch basename, nothing else."""

import grp
import json
import os
from pathlib import Path
import pwd
import runpy
import stat
import sys

POLICY = Path("/usr/local/libexec/pnp-scratch-policy/prepare-generation-scratch.py")


class Refused(Exception):
    pass


def policy_module():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise Refused("the provisioner requires its installed isolated interpreter")
    for path in (POLICY, *POLICY.parents):
        info = path.lstat()
        expected = stat.S_ISREG if path == POLICY else stat.S_ISDIR
        if (not expected(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
                or info.st_mode & (0o222 if path == POLICY else 0o022)):
            raise Refused("scratch policy must be a protected root-owned file under protected directories")
    return runpy.run_path(str(POLICY))


def create(policy, name):
    if not policy["NAME"].fullmatch(name):
        raise Refused("expected one bounded single-component generation name")
    owner = pwd.getpwnam("ace")
    group = grp.getgrnam("ace")
    if owner.pw_uid == 0 or group.gr_gid == 0 or owner.pw_gid != group.gr_gid:
        raise Refused("expected the non-root ace account and its ace primary group")

    with policy["verified_scratch_mount"](name) as opened:
        _, parent, _, mount_id, parent_info, device, _ = opened
        # mkdir is the sole create edge. An existing name, including a
        # directory or symlink, is never opened, adopted, repaired or renamed.
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            raise Refused("scratch leaf already exists; refusing to modify it") from None
        with policy["_directory"](name, parent_fd=parent, mount_id=mount_id) as fd:
            before = os.fstat(fd)
            if ((before.st_uid, before.st_gid) != (0, 0) or before.st_dev != parent_info.st_dev
                    or stat.S_IMODE(before.st_mode) != 0o700 or os.listdir(fd)):
                raise Refused("the newly created leaf is not an empty private directory on the approved mount")
            os.fsync(fd)
            os.fsync(parent)
            os.fchown(fd, owner.pw_uid, group.gr_gid)
            os.fsync(fd)
            after = os.fstat(fd)
            if ((after.st_uid, after.st_gid) != (owner.pw_uid, group.gr_gid)
                    or stat.S_IMODE(after.st_mode) != 0o700):
                raise Refused("the new leaf did not reach the expected ace:ace 0700 state")
            return dict(status="created", generation=name, root=policy["MOUNT"] + "/" + name,
                        device=device, mount_id=mount_id, inode=after.st_ino,
                        uid=after.st_uid, gid=after.st_gid, mode="0700")


def main():
    if len(sys.argv) != 2 or os.geteuid() != 0:
        print("scratch provisioning refused: root and one generation name are required", file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        policy = policy_module()
        try:
            receipt = create(policy, sys.argv[1])
        except policy["Refused"] as exc:
            raise Refused(str(exc)) from None
        print(json.dumps(receipt, sort_keys=True))
        return 0
    except Refused as exc:
        print(f"scratch provisioning refused: {exc}", file=sys.stderr)
    except (OSError, KeyError) as exc:
        message = exc.strerror if isinstance(exc, OSError) else "missing ace account or group"
        print(f"scratch provisioning failed: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
