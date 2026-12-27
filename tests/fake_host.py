"""A host whose disk is a folder on this computer, to run the remote code without SSH."""

from __future__ import annotations

import errno
import os
import posixpath
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace

from niksnaks_hosting.shared.remote.paths import RemotePath
from niksnaks_hosting.shared.remote.sftp_fs import SftpFs
from niksnaks_hosting.shared.remote.ssh_client import CommandResult


class _Handle:
    def __init__(self, fh):
        self._fh = fh

    def prefetch(self):
        pass

    def set_pipelined(self, _on=True):
        pass

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __iter__(self):
        return iter(self._fh)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._fh.close()


class FakeSftp:
    """The calls SftpFs makes on a paramiko SFTPClient, answered from a local folder."""

    def __init__(self, disk: Path):
        self.disk = disk

    def local(self, path) -> Path:
        return self.disk / str(path).lstrip("/")

    def stat(self, path):
        return os.stat(self.local(path))

    def lstat(self, path):
        return os.lstat(self.local(path))

    def normalize(self, path):
        return posixpath.normpath(path)

    def listdir(self, path):
        return os.listdir(self.local(path))

    def listdir_attr(self, path):
        folder = self.local(path)
        return [SimpleNamespace(filename=name, st_mode=os.lstat(folder / name).st_mode) for name in os.listdir(folder)]

    def mkdir(self, path, mode=0o777):
        os.mkdir(self.local(path), mode)

    def rmdir(self, path):
        os.rmdir(self.local(path))

    def remove(self, path):
        os.remove(self.local(path))

    def posix_rename(self, source, target):
        os.replace(self.local(source), self.local(target))

    def rename(self, source, target):
        if os.path.lexists(self.local(target)):
            raise OSError(errno.EEXIST, "exists", str(target))
        os.rename(self.local(source), self.local(target))

    def chmod(self, path, mode):
        os.chmod(self.local(path), mode)

    def open(self, path, mode="r"):
        return _Handle(open(self.local(path), mode if "b" in mode else mode + "b"))


class FakeOps:
    platform = "posix"

    def __init__(self, sftp: FakeSftp):
        self.sftp = sftp
        self.unpack_fails = False

    def to_native(self, path) -> str:
        return str(path)

    def remove_tree(self, host, path: str) -> None:
        target = self.sftp.local(path)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)

    def extract_archive(self, host, archive: str, dest: str, timeout: float | None = None) -> CommandResult:
        if self.unpack_fails:
            return CommandResult(9, "", "unzip: cannot find or open the archive")
        try:
            with zipfile.ZipFile(self.sftp.local(archive)) as zf:
                zf.extractall(self.sftp.local(dest))
        except (OSError, zipfile.BadZipFile) as e:
            return CommandResult(1, "", str(e))
        return CommandResult(0, "", "")


class FakeHost:
    def __init__(self, disk: Path, name: str = "testhost"):
        self.id = "test-host"
        self.name = name
        self.home = "/home/test"
        self.sftp = FakeSftp(disk)
        connection = SimpleNamespace(sftp=lambda: self.sftp, credentials=SimpleNamespace(label=name))
        self.fs = SftpFs(connection)
        self.ops = FakeOps(self.sftp)

    def path(self, value) -> RemotePath:
        return value if isinstance(value, RemotePath) else self.fs.path(str(value))

    def to_native(self, path) -> str:
        return str(path)

    def upload(self, local_path, remote_path, progress=None) -> None:
        self.fs.upload(local_path, str(self.path(remote_path)))

    def download(self, remote_path, local_path, progress=None) -> None:
        self.fs.download(str(self.path(remote_path)), local_path)
