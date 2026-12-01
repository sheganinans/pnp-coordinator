#!/usr/bin/env python3
"""Prepare one reviewed EC2 generation's scratch leaf; never start a service."""

import argparse
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import subprocess
import sys


DATA = "/mnt/pnp-data"
STAGE = DATA + "/pnp-gleam-v4-stage"
MOUNT = DATA + "/pnp-gleam-scratch"
IMAGE = DATA + "/.pnp-gleam-storage/scratch.ext4"
IMAGE_SIZE = 4 * 1024**3
PYTHON = "/nix/store/d69yn2v7lzyh29rykj0ldnih67xps5s0-python3-3.12.13/bin/python3.12"
XATTR = "trusted.pnp_gleam_scratch_v1"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UNIT = re.compile(r"pnp-gleam-managed-[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.service")
COMPONENT = re.compile(r"[A-Za-z0-9._+@=-]{1,255}")
DEVICE = re.compile(r"[0-9]+:[0-9]+")
MOUNT_ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
BOOT_LIMIT = 1024 * 1024
MOUNTINFO_LIMIT = 1024 * 1024


class Refused(Exception):
    """The requested identity or its backing filesystem was not verified."""


def _below(path, parent):
    return path.startswith(parent + "/")


def _plain_path(path):
    return (path.startswith("/") and len(path) < 4096
            and all(part not in (".", "..") and COMPONENT.fullmatch(part)
                    for part in path[1:].split("/")))


def _identity(args):
    if not NAME.fullmatch(args.generation) or not UNIT.fullmatch(args.unit):
        raise Refused("expected a simple generation and a pnp-gleam-managed-*.service unit")
    if (not all(_plain_path(path) and _below(path, STAGE) for path in (args.cwd, args.state, args.boot))
            or args.cwd == args.state or args.boot != args.cwd + "/boot.json"):
        raise Refused("expected canonical staged cwd and separate state, with boot at cwd/boot.json")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", args.boot_sha256):
        raise Refused("expected a full boot SHA-256")
    return dict(generation=args.generation, unit=args.unit, cwd=args.cwd,
                state=args.state, boot=args.boot, boot_sha256=args.boot_sha256.lower())


def _mount_path(encoded):
    def unescape(match):
        value = MOUNT_ESCAPES.get(match[1])
        if value is None:
            raise Refused("malformed Linux mountinfo path escape")
        return value

    return re.sub(r"\\([0-7]{3}|)", unescape, encoded)


def _verified_mount_id(raw, device, mount, leaf):
    if (not DEVICE.fullmatch(device) or not mount.startswith("/")
            or os.path.dirname(leaf) != mount or os.path.basename(leaf) in ("", ".", "..")):
        raise Refused("expected scratch at a direct child of the approved mount")
    found = None
    seen = set()
    for line in raw.removesuffix("\n").split("\n"):
        before, separator, after = line.partition(" - ")
        left, right = before.split(" "), after.split(" ")
        if (not separator or len(left) < 6 or len(right) != 3 or "" in left or "" in right
                or not re.fullmatch(r"[0-9]{1,20}", left[0])
                or not re.fullmatch(r"[0-9]{1,20}", left[1])
                or not DEVICE.fullmatch(left[2])):
            raise Refused("malformed Linux mountinfo")
        mount_id = int(left[0])
        if mount_id in seen:
            raise Refused("duplicate Linux mount ID")
        seen.add(mount_id)
        entry_device, root, target, vfs = left[2:6]
        target = _mount_path(target)
        if not target.startswith("/") or not root.startswith("/"):
            raise Refused("malformed Linux mountinfo path")
        fs_type, _, superblock = right
        if target == mount:
            if found is not None or entry_device != device or root != "/" or fs_type != "ext4":
                raise Refused("scratch must be a single mount of the entire approved ext4 filesystem")
            vfs, superblock = set(vfs.split(",")), set(superblock.split(","))
            if (not {"rw", "nosuid", "nodev"} <= vfs or "rw" not in superblock
                    or {"ro", "prjquota"} & (vfs | superblock) or {"suid", "dev"} & vfs):
                raise Refused("scratch ext4 requires rw,nosuid,nodev and no project quota")
            found = mount_id
        elif entry_device == device:
            raise Refused("scratch filesystem has another mount or bind alias")
        elif _below(target, mount):
            raise Refused("the approved scratch mount contains a nested mount")
    if found is None:
        raise Refused("the approved scratch path is not mounted")
    return found


def validate_mountinfo(raw: str, device: str, mount: str, leaf: str) -> None:
    _verified_mount_id(raw, device, mount, leaf)


def _bounded(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise Refused("preflight input exceeds its read limit")
    return data


def _kernel_file(path, limit):
    with open(path, "rb") as stream:
        return _bounded(stream, limit)


def _fd_mount_id(fd):
    data = _kernel_file(f"/proc/self/fdinfo/{fd}", 4096)
    match = re.search(rb"^mnt_id:\t([0-9]{1,20})$", data, re.MULTILINE)
    if not match:
        raise Refused("Linux did not report the opened descriptor's mount ID")
    return int(match[1])


@contextmanager
def _directory(path, *, parent_fd=None, mount_id=None):
    """Open each component below the supplied descriptor without following links."""
    fd = os.open("/", DIR_FLAGS) if parent_fd is None else os.dup(parent_fd)
    try:
        for part in path.lstrip("/").split("/"):
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if mount_id is not None and _fd_mount_id(fd) != mount_id:
                raise Refused("a staged or image directory crosses the data mount")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_at(parent_fd, name, mount_id):
    # O_PATH lets us reject symlinks, FIFOs and devices before opening their contents.
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _fd_mount_id(fd) != mount_id:
            raise Refused("boot and image must be single-link regular files on the data mount")
        yield fd, info
    finally:
        os.close(fd)


def _pairs(entries):
    result = {}
    for key, value in entries:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("not a JSON constant")


def _boot(cwd_fd, mount_id, digest, leaf, uid):
    with _regular_at(cwd_fd, "boot.json", mount_id) as (fd, before):
        if before.st_uid != uid or stat.S_IMODE(before.st_mode) not in (0o400, 0o600):
            raise Refused("reviewed boot file must be ace-owned and private (0400 or 0600)")
        if not 0 < before.st_size <= BOOT_LIMIT:
            raise Refused("boot file size is outside the allowed bounds")
        with open(os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC | os.O_NOATIME), "rb") as stream:
            body = _bounded(stream, BOOT_LIMIT)
        current = os.stat("boot.json", dir_fd=cwd_fd, follow_symlinks=False)
        if (len(body) != before.st_size or
                (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size)
                != (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns, current.st_size)):
            raise Refused("boot file changed during verification")
    if hashlib.sha256(body).hexdigest() != digest:
        raise Refused("boot SHA-256 does not match the reviewed digest")
    try:
        config = json.loads(body.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise Refused("reviewed boot file is not unambiguous UTF-8 JSON") from None
    expected = dict(root=leaf, image=IMAGE, max_bytes=IMAGE_SIZE)
    scratch = config.get("scratch_volume") if isinstance(config, dict) else None
    if not isinstance(scratch, dict) or type(scratch.get("max_bytes")) is not int or scratch != expected:
        raise Refused("reviewed scratch_volume does not specify the exact generation leaf and approved image/size")


def _image(data_fd, data_info, data_mount_id, device):
    sysfs = "/sys/dev/block/" + device
    if not re.fullmatch(r"\.\./\.\./devices/virtual/block/loop[0-9]+", os.readlink(sysfs)):
        raise Refused("scratch must be backed by an entire loop device")
    loop = sysfs + "/loop/"
    if (_kernel_file(loop + "backing_file", 4096) != os.fsencode(IMAGE) + b"\n"
            or _kernel_file(loop + "offset", 32) != b"0\n"
            or _kernel_file(loop + "sizelimit", 32) != b"0\n"):
        raise Refused("loop backing file, offset or size limit does not match the approved whole image")
    parent, name = os.path.split(IMAGE[len(DATA) + 1:])
    with _directory(parent, parent_fd=data_fd, mount_id=data_mount_id) as parent_fd:
        directory = os.fstat(parent_fd)
        if directory.st_uid != 0 or stat.S_IMODE(directory.st_mode) & 0o022:
            raise Refused("the image directory must be root-owned and not group/world writable")
        with _regular_at(parent_fd, name, data_mount_id) as (_, info):
            if (info.st_dev != data_info.st_dev or (info.st_uid, info.st_gid) != (0, 0)
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != IMAGE_SIZE
                    or info.st_blocks * 512 < IMAGE_SIZE):
                raise Refused("expected the exact root:root 0600 fully allocated 4 GiB loop image")
            return info


def _prepare_leaf(parent_fd, leaf, binding, uid, gid, check, xattr):
    if not NAME.fullmatch(leaf):
        raise Refused("scratch leaf must be a safe single basename")
    parent = os.fstat(parent_fd)
    mount_id = _fd_mount_id(parent_fd)
    try:
        try:
            fd = os.open(leaf, DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            if check:
                return "would_create", None
            # Another creator winning this name is a refusal, not permission to adopt it.
            os.mkdir(leaf, 0o700, dir_fd=parent_fd)
            fd = os.open(leaf, DIR_FLAGS, dir_fd=parent_fd)
            created = True
        else:
            created = False
        try:
            info = os.fstat(fd)
            if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                    or info.st_dev != parent.st_dev or _fd_mount_id(fd) != mount_id):
                raise Refused("scratch leaf must be a real 0700 directory on the approved mount")
            if created:
                if info.st_uid != os.geteuid() or os.listdir(fd):
                    raise Refused("new scratch leaf did not remain empty and owned by its creator")
                # Persist the once-only marker and directory entry before giving ace ownership.
                # An interrupted pre-handoff leaf is not eligible for repair or adoption.
                os.setxattr(fd, xattr, binding, flags=os.XATTR_CREATE)
                os.fsync(fd)
                os.fsync(parent_fd)
                os.fchown(fd, uid, gid)
                os.fsync(fd)
                info = os.fstat(fd)
            if ((info.st_uid, info.st_gid) != (uid, gid) or not stat.S_ISDIR(info.st_mode)
                    or stat.S_IMODE(info.st_mode) != 0o700 or os.getxattr(fd, xattr) != binding):
                raise Refused("scratch leaf owner, mode, or binding does not match the exact request")
            return ("created" if created else "verified"), info
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            raise Refused("scratch leaf has no owner binding; refusing adoption") from None
        raise Refused(f"scratch leaf could not be safely prepared: {exc.strerror}") from None


def prepare_leaf(parent_fd: int, leaf: str, binding: bytes, uid: int, gid: int, *,
                 check: bool = False, xattr: str = XATTR) -> str:
    status, _ = _prepare_leaf(parent_fd, leaf, binding, uid, gid, check, xattr)
    return status


@contextmanager
def verified_scratch_mount(generation):
    """Pin the approved mounted filesystem and its backing image while a leaf is prepared."""
    if not NAME.fullmatch(generation):
        raise Refused("expected a bounded single-component generation name")
    leaf = MOUNT + "/" + generation
    with (_directory(DATA) as data_fd,
          _directory(os.path.basename(MOUNT), parent_fd=data_fd) as mount_fd):
        fcntl.flock(mount_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data_info, mount_info = os.fstat(data_fd), os.fstat(mount_fd)
        major, minor = os.major(mount_info.st_dev), os.minor(mount_info.st_dev)
        if ((mount_info.st_uid, mount_info.st_gid) != (0, 0) or stat.S_IMODE(mount_info.st_mode) != 0o755
                or major != 7 or mount_info.st_dev == data_info.st_dev):
            raise Refused("expected the separate root:root 0755 scratch loop mount")
        data_mount_id = _fd_mount_id(data_fd)
        device = f"{major}:{minor}"
        image = _image(data_fd, data_info, data_mount_id, device)
        raw = os.fsdecode(_kernel_file("/proc/self/mountinfo", MOUNTINFO_LIMIT))
        mount_id = _verified_mount_id(raw, device, MOUNT, leaf)
        if _fd_mount_id(mount_fd) != mount_id:
            raise Refused("opened scratch directory is not the approved mount")
        yield data_fd, mount_fd, data_mount_id, mount_id, mount_info, device, image


def _remote(args, identity):
    leaf = MOUNT + "/" + args.generation
    try:
        owner = pwd.getpwnam("ace")
    except KeyError:
        raise Refused("missing runtime account named ace") from None
    if owner.pw_uid == 0:
        raise Refused("expected a non-root runtime account named ace")
    with verified_scratch_mount(args.generation) as opened:
        data_fd, mount_fd, data_mount_id, mount_id, mount_info, device, image = opened
        with _directory(os.path.basename(STAGE), parent_fd=data_fd, mount_id=data_mount_id) as stage_fd:
            with (_directory(args.cwd[len(STAGE) + 1:], parent_fd=stage_fd, mount_id=data_mount_id) as cwd_fd,
                  _directory(args.state[len(STAGE) + 1:], parent_fd=stage_fd, mount_id=data_mount_id) as state_fd):
                cwd = os.fstat(cwd_fd)
                if cwd.st_uid != owner.pw_uid or stat.S_IMODE(cwd.st_mode) != 0o700:
                    raise Refused("staged cwd must be an ace-owned mode 0700 directory")
                state = os.fstat(state_fd)
                if state.st_uid != owner.pw_uid or stat.S_IMODE(state.st_mode) != 0o700:
                    raise Refused("staged state must be an ace-owned mode 0700 directory")
                _boot(cwd_fd, data_mount_id, identity["boot_sha256"], leaf, owner.pw_uid)
                # The operator owns staging and could rename a directory during the check.
                if (os.readlink(f"/proc/self/fd/{cwd_fd}") != args.cwd
                        or os.readlink(f"/proc/self/fd/{state_fd}") != args.state):
                    raise Refused("staged cwd or state moved during verification")
                # Keep retries tied to the same actual staged directories and
                # image, not merely reusable path names. Filesystem IDs do
                # not depend on the loop device's number after a reboot.
                objects = dict(data_fs=os.fstatvfs(data_fd).f_fsid,
                               scratch_fs=os.fstatvfs(mount_fd).f_fsid,
                               image_inode=image.st_ino, cwd_inode=cwd.st_ino,
                               state_inode=state.st_ino)
                binding = hashlib.sha256(b"pnp-gleam-scratch-v1\0" + json.dumps(
                    [identity, objects], sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
                status, info = _prepare_leaf(mount_fd, args.generation, binding.encode("ascii"),
                                             owner.pw_uid, owner.pw_gid, args.check, XATTR)
        return dict(identity, **objects, status=status, binding_sha256=binding, scratch_root=leaf,
                    mount=MOUNT, mount_id=mount_id, mount_device=device, mount_inode=mount_info.st_ino,
                    image=IMAGE, image_size=IMAGE_SIZE,
                    leaf_inode=None if info is None else info.st_ino, uid=owner.pw_uid, gid=owner.pw_gid)


def _parser(remote):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    if not remote:
        parser.add_argument("--ssh-config", required=True, type=Path, help="existing pinned owner SSH config")
    parser.add_argument("--generation", required=True)
    parser.add_argument("--unit", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--boot", required=True)
    parser.add_argument("--boot-sha256", required=True)
    parser.add_argument("--check", action="store_true", help="verify without creating a leaf")
    return parser


def _send(args, identity):
    arguments = []
    for key, value in identity.items():
        arguments.extend(("--" + key.replace("_", "-"), value))
    if args.check:
        arguments.append("--check")
    executable = shlex.quote(PYTHON)
    command = (f"test -f {executable} && test -O {executable} && test -x {executable} && exec "
               + shlex.join([PYTHON, "-I", "-S", "-B", "-", "_remote", *arguments]))
    return subprocess.run([
        "ssh", "-F", os.fspath(args.ssh_config), "-T", "-S", "none",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
        "-o", "PreferredAuthentications=publickey", "-o", "ClearAllForwardings=yes",
        "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "PermitLocalCommand=no",
        "-o", "StdinNull=no", "-o", "User=root", "--", "pnp-ec2-admin", command,
    ], input=Path(__file__).read_bytes(), check=False).returncode


def main():
    remote = sys.argv[1:2] == ["_remote"]
    try:
        if remote:
            if os.geteuid() != 0 or sys.argv[0] != "-" or sys.executable != PYTHON:
                raise Refused("remote preflight requires root and the pinned interpreter via stdin")
            interpreter = os.stat(PYTHON)
            if (not stat.S_ISREG(interpreter.st_mode) or interpreter.st_uid != 0
                    or stat.S_IMODE(interpreter.st_mode) & 0o022):
                raise Refused("pinned interpreter is not a protected root-owned regular file")
            os.umask(0o077)
        args = _parser(remote).parse_args(sys.argv[2 if remote else 1:])
        identity = _identity(args)
        if not remote:
            return _send(args, identity)
        print(json.dumps(_remote(args, identity), sort_keys=True))
        return 0
    except Refused as exc:
        print(f"scratch preflight refused: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"scratch preflight could not complete: {exc.strerror}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
