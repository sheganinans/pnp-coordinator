"""Durable local release selection and immutable task admissions."""

from __future__ import annotations

import ast
from collections.abc import Generator as GeneratorIterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import zipfile


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError("expected a lowercase SHA-256 digest")
    return value

def _string(value: object) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("expected a nonempty string without NULs")
    return value


@contextmanager
def _file(path: str | Path, directory: int | None = None) -> GeneratorIterator[io.BufferedReader, None, None]:
    with io.open(os.open(path, _READ, dir_fd=directory), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"not a regular file: {path}")
        yield stream


def _python_hash(path: Path) -> str:
    with _file(path) as stream:
        if not os.fstat(stream.fileno()).st_mode & 0o111:
            raise ValueError(f"not an executable Python path: {path}")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _release_version(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        module = ast.parse(archive.read("opengoat/core.py"))
    values = [
        node.value for node in module.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
    ]
    if len(values) != 1 or not isinstance(values[0], ast.Constant):
        raise ValueError("OpenGoat archive does not declare a literal VERSION")
    return _string(values[0].value)


@dataclass(frozen=True, slots=True)
class Generation:
    id: str
    python: Path
    ogzip: Path
    sha256: str
    version: str
    worker_argv: tuple[str, ...]
    _settings: bytes = field(repr=False)

    @property
    def model_settings(self) -> dict:
        """Return a detached copy of the exact registered JSON settings."""
        return json.loads(self._settings)


class GenerationStore:
    """Private local store. Activation and admission share one writer lock."""

    def __init__(self, root: str | Path):
        self.root = Path(root).absolute()
        if not self.root.name or ".." in self.root.parts:
            raise ValueError("expected a dedicated store directory without '..'")

    @contextmanager
    def _directory(self, *, write: bool = False) -> GeneratorIterator[int, None, None]:
        # Open each component relative to the previous descriptor instead of
        # following even intermediate symlinks in the configured state path.
        fd = os.open("/", _DIR)
        try:
            for index, name in enumerate(self.root.parts[1:], 2):
                last = index == len(self.root.parts)
                try:
                    child = os.open(name, _DIR, dir_fd=fd)
                except FileNotFoundError:
                    if not (last and write):
                        raise
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    os.fsync(fd)
                    child = os.open(name, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                if last:
                    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                        raise PermissionError(f"generation store is not owner-controlled: {self.root}")
                elif info.st_uid not in (0, os.geteuid()) or (
                    info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
                ):
                    raise PermissionError(f"untrusted generation store ancestor: {name}")
            if write:
                lock = os.open("writer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                               0o600, dir_fd=fd)
                try:
                    if not stat.S_ISREG(os.fstat(lock).st_mode):
                        raise ValueError("generation writer lock is not a regular file")
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    yield fd
                finally:
                    os.close(lock)
            else:
                yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _read(fd: int, name: str) -> bytes | None:
        try:
            with _file(name, fd) as stream:
                return stream.read()
        except FileNotFoundError:
            return None

    @staticmethod
    def _write(fd: int, name: str, data: bytes, *, replace: bool = False) -> None:
        temp = ".tmp-" + secrets.token_hex(16)
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o400, dir_fd=fd), "wb") as stream:
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                if replace:
                    os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                else:
                    os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass

    def register(self, *, python: str | Path, ogzip: str | Path, sha256: str, version: str,
                 worker_argv: Sequence[str], model_settings: Mapping[str, object]) -> Generation:
        """Validate and store a release without changing the active generation."""
        _digest(sha256)
        _string(version)
        if isinstance(worker_argv, (str, bytes)):
            raise ValueError("worker_argv must be a sequence of arguments")
        argv = tuple(worker_argv)
        if not all(isinstance(arg, str) and "\0" not in arg for arg in argv):
            raise ValueError("worker_argv must contain strings without NULs")
        with _file(ogzip) as stream:
            archive = stream.read()
        if _sha(archive) != sha256:
            raise ValueError("OpenGoat archive SHA-256 mismatch")
        if _release_version(archive) != version:
            raise ValueError("OpenGoat archive version mismatch")
        # Keep the launch path: resolving a venv's python symlink before
        # execution would silently change Python's environment.
        executable = Path(python).absolute()
        target = executable.resolve(strict=True)
        settings = dict(model_settings)
        manifest = _json({"python": str(executable), "python_target": str(target),
                          "python_sha256": _python_hash(target),
                          "sha256": sha256, "version": version, "worker_argv": argv,
                          "model_settings": settings})
        stored_settings = json.loads(manifest)["model_settings"]
        if stored_settings != settings:
            raise ValueError("model_settings must contain JSON values with string keys")
        generation_id = _sha(manifest)
        with self._directory(write=True) as fd:
            release_name = f"release-{sha256}.pyz"
            existing = self._read(fd, release_name)
            if existing is None:
                self._write(fd, release_name, archive)
            elif _sha(existing) != sha256:
                raise ValueError("stored OpenGoat archive SHA-256 mismatch")
            manifest_name = f"generation-{generation_id}.json"
            existing = self._read(fd, manifest_name)
            if existing is None:
                self._write(fd, manifest_name, manifest)
            elif existing != manifest:
                raise ValueError("stored generation manifest SHA-256 mismatch")
        return Generation(generation_id, executable, self.root / release_name, sha256, version, argv,
                          _json(stored_settings))

    def _get(self, fd: int, generation_id: str) -> Generation:
        _digest(generation_id)
        manifest = self._read(fd, f"generation-{generation_id}.json")
        if manifest is None:
            raise KeyError(generation_id)
        if _sha(manifest) != generation_id:
            raise ValueError("stored generation manifest SHA-256 mismatch")
        data = json.loads(manifest)
        sha256 = _digest(data["sha256"])
        release_name = f"release-{sha256}.pyz"
        with _file(release_name, fd) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
                raise ValueError("stored OpenGoat archive SHA-256 mismatch")
        python = Path(data["python"])
        target = Path(data["python_target"])
        if not python.is_absolute() or python.resolve(strict=True) != target or (
            _python_hash(target) != data["python_sha256"]
        ):
            raise ValueError("pinned Python executable SHA-256 mismatch")
        return Generation(generation_id, python, self.root / release_name, sha256, data["version"],
                          tuple(data["worker_argv"]), _json(data["model_settings"]))

    def get(self, generation_id: str) -> Generation:
        with self._directory() as fd:
            return self._get(fd, generation_id)

    def activate(self, generation_id: str, *, expected_current: str | None = None) -> Generation:
        """Select future admissions, optionally rejecting a stale rollout."""
        if expected_current is not None:
            _digest(expected_current)
        with self._directory(write=True) as fd:
            generation = self._get(fd, generation_id)
            if expected_current is not None:
                current = self._read(fd, "active")
                if current != expected_current.encode("ascii"):
                    raise ValueError("active generation changed; rollout was not applied")
            self._write(fd, "active", generation_id.encode("ascii"), replace=True)
            return generation

    def rollback(self, generation_id: str, *, expected_current: str | None = None) -> Generation:
        return self.activate(generation_id, expected_current=expected_current)

    def _selected(self, fd: int, name: str) -> Generation | None:
        record = self._read(fd, name)
        return None if record is None else self._get(fd, record.decode("ascii"))

    def active(self) -> Generation | None:
        if not self.root.exists():
            return None
        with self._directory() as fd:
            return self._selected(fd, "active")

    @staticmethod
    def _binding_name(task_id: str, agent_id: str | None = None) -> str:
        _string(task_id)
        if agent_id is not None:
            _string(agent_id)
        return "binding-" + _sha(_json([task_id, agent_id]))

    def bind(self, task_id: str, agent_id: str | None = None, *,
             generation_id: str | None = None) -> Generation:
        """Admit idempotently, optionally pinning a previously selected release."""
        if generation_id is not None:
            _digest(generation_id)
        task_name = self._binding_name(task_id)
        agent_name = self._binding_name(task_id, agent_id) if agent_id is not None else None
        with self._directory(write=True) as fd:
            generation = self._selected(fd, task_name)
            if generation is None:
                generation = (self._selected(fd, "active") if generation_id is None
                              else self._get(fd, generation_id))
                if generation is None:
                    raise RuntimeError("no active OpenGoat generation")
                self._write(fd, task_name, generation.id.encode("ascii"))
            elif generation_id is not None and generation.id != generation_id:
                raise ValueError("requested generation does not match task generation")
            if agent_name is not None:
                record = self._read(fd, agent_name)
                selected = generation.id.encode("ascii")
                if record is None:
                    self._write(fd, agent_name, selected)
                elif record != selected:
                    raise ValueError("agent generation does not match task generation")
            return generation

    def binding(self, task_id: str, agent_id: str | None = None) -> Generation | None:
        name = self._binding_name(task_id, agent_id)
        if not self.root.exists():
            return None
        with self._directory() as fd:
            generation = self._selected(fd, name)
            if generation is not None and agent_id is not None:
                if self._read(fd, self._binding_name(task_id)) != generation.id.encode("ascii"):
                    raise ValueError("agent generation does not match task generation")
            return generation
