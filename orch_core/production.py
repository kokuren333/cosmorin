# SPDX-License-Identifier: Apache-2.0
"""Production layout and mount-pinned access to its content store."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path
import tomllib
from uuid import uuid4

from .schema import Invalid
from .workflow_contract import keys

AREAS = ("projects", "assets", "artifacts", "cache", "imports", "exports")
BLOB_PREFIX = "production:"
DEFAULT_SETTINGS = Path(__file__).resolve().parents[1] / "config/orch.toml"


class StorageUnavailable(Invalid):
    pass


@dataclass(frozen=True)
class ProductionStorage:
    mount: Path
    directory: str

    @staticmethod
    def read(raw, base):
        if raw is None:
            return None
        values = keys(raw, "mount directory", "production")
        mount = values.get("mount")
        directory = values.get("directory")
        if "directory" not in values and DEFAULT_SETTINGS.is_file():
            with DEFAULT_SETTINGS.open("rb") as settings:
                directory = tomllib.load(settings).get("production", {}).get("directory")
        if not isinstance(mount, str) or not mount or not isinstance(directory, str):
            raise Invalid("production requires a mount and directory")
        mount = Path(os.path.abspath(base / Path(mount).expanduser()))
        if mount == mount.parent or not directory or Path(directory).parts != (directory,) or directory == "..":
            raise Invalid("invalid production mount or directory")
        return ProductionStorage(mount, directory)

    @staticmethod
    def mount_id(fd):
        with open(f"/proc/self/fdinfo/{fd}", encoding="utf-8") as info:
            return next(line.split()[1] for line in info if line.startswith("mnt_id:"))

    @contextmanager
    def area(self, name, *, create=False):
        if name not in AREAS:
            raise ValueError("invalid production area")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fds = []

        def opened(path, *, parent=None, make=False):
            if make:
                try:
                    os.mkdir(path, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            fd = os.open(path, flags, dir_fd=parent)
            fds.append(fd)
            return fd

        try:
            try:
                parent = opened(self.mount.parent)
                mount = opened(self.mount.name, parent=parent)
                mount_id = self.mount_id(mount)
                if mount_id == self.mount_id(parent):
                    raise StorageUnavailable("production_storage_unavailable")
                root = opened(self.directory, parent=mount, make=create)
                if self.mount_id(root) != mount_id:
                    raise StorageUnavailable("production_storage_unavailable")
                area = opened(name, parent=root, make=create)
                if self.mount_id(area) != mount_id or os.fstatvfs(area).f_flag & os.ST_RDONLY:
                    raise StorageUnavailable("production_storage_unavailable")
            except OSError as error:
                raise StorageUnavailable("production_storage_unavailable") from error
            yield area
        finally:
            for fd in reversed(fds):
                os.close(fd)

    def path(self, name):
        return self.mount / self.directory / name

    def initialize(self):
        for name in AREAS:
            with self.area(name, create=True):
                pass

    def available(self):
        try:
            with self.area("cache"), self.area("artifacts"), self.area("assets"):
                return True
        except StorageUnavailable:
            return False

    @contextmanager
    def blob_area(self, area):
        try:
            with self.area(area) as fd:
                yield fd
        except OSError as error:
            raise StorageUnavailable("production_storage_unavailable") from error

    def put(self, sha, body, *, area="artifacts"):
        with self.blob_area(area) as fd:
            try:
                existing = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                pass
            else:
                with os.fdopen(existing, "rb") as blob:
                    if file_digest(blob, "sha256").hexdigest() == sha:
                        return
            temp = f".{uuid4().hex}.tmp"
            try:
                descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
                with os.fdopen(descriptor, "wb") as file:
                    file.write(body)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temp, sha, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass

    def read_blob(self, sha):
        with self.blob_area("artifacts") as fd:
            with os.fdopen(os.open(sha, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as blob:
                return blob.read()

    def unlink_blob(self, sha):
        with self.blob_area("artifacts") as fd:
            try:
                os.unlink(sha, dir_fd=fd)
            except FileNotFoundError:
                pass
