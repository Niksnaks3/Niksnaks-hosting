from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.remote.ssh_client import SshError
from niksnaks_hosting.shared.utils.constants import get_adoptium_jre_url_for

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

# Runtimes are next to the servers in the login user's home, so installing one never needs
# root or Administrator.
REMOTE_JRES_DIR = "niksnaks-hosting/jres"

ProgressFn = Callable[[float, str], None]


class RemoteJavaManager:
    """Installs a Java runtime on a host and finds it again.

    The build depends on the host's platform and architecture, not on this computer's. The
    download runs on the host.
    """

    def __init__(self, host: SshHost) -> None:
        self.host = host
        self._arch: str = ""

    @property
    def jres_dir(self) -> str:
        return f"{self.host.home}/{REMOTE_JRES_DIR}"

    def machine(self) -> str:
        """The host's architecture, as Adoptium's arch map names it."""
        if self._arch:
            return self._arch
        # Already known when the platform was detected.
        if self.host.arch:
            self._arch = self.host.arch
            return self._arch
        result = self.host.run(["uname", "-m"], timeout=20)
        self._arch = result.stdout.strip() or "x86_64"
        return self._arch

    def java_path(self, java_version: int) -> str:
        """The app's own runtime for this version, or the host's java, or nothing."""
        managed = self._find_managed(java_version)
        if managed:
            return managed
        system = self.host.which(self.host.ops.java_binary)
        if system and self._version_of(system) >= java_version:
            return system
        return ""

    def jre_roots(self, java_version: int) -> list[str]:
        """Where a runtime of this version may already be, best first.

        The second entry is for an adopted server. A copy of this app on that machine has its
        own runtimes in the same layout, and using one saves a download of a few hundred
        megabytes.
        """
        version = int(java_version)
        roots = [f"{self.jres_dir}/jre-{version}"]
        try:
            far_data = self.host.ops.default_data_dir(self.host)
        except Exception:
            far_data = ""
        if far_data:
            roots.append(f"{far_data}/jres/jre-{version}")
        return roots

    def _find_managed(self, java_version: int) -> str:
        """Search for the binary, because the folder name is not known.

        The archive unpacks to one folder with the version in its name, such as
        jdk-21.0.5+11-jre. The search uses SFTP and no shell, so it works the same on both
        platforms.
        """
        binary = self.host.ops.java_binary
        for root_path in self.jre_roots(java_version):
            root = self.host.path(root_path)
            try:
                entries = sorted((entry for entry in root.iterdir()), key=lambda p: p.name)
            except Exception:
                continue
            for entry in entries:
                candidate = entry / "bin" / binary
                try:
                    if candidate.is_file():
                        return self.host.to_native(str(candidate))
                except Exception:
                    continue
        return ""

    def _version_of(self, java_binary: str) -> int:
        result = self.host.run([java_binary, "-version"], timeout=30)
        match = re.search(r'version "(\d+)(?:\.(\d+))?', result.output)
        if not match:
            return 0
        major = int(match.group(1))
        if major == 1 and match.group(2):
            return int(match.group(2))
        return major

    def ensure_java(self, java_version: int, progress: ProgressFn | None = None) -> str:
        """The path to a runtime of at least this version. Installs one if needed."""
        existing = self.java_path(java_version)
        if existing:
            return existing

        java_version = int(java_version)
        ops = self.host.ops
        url, archive_type = get_adoptium_jre_url_for(java_version, ops.java_os_name, self.machine())
        root = f"{self.jres_dir}/jre-{java_version}"
        archive = f"{root}/download.{archive_type}"

        self.host.path(root).mkdir(parents=True, exist_ok=True)
        if progress:
            progress(0.0, _("Downloading Java {} on {}").format(java_version, self.host.name))

        # Adoptium redirects to the real file. Every downloader used here follows that.
        self.host.fetch_url(
            url,
            archive,
            progress=(lambda f, n: progress(f * 0.8, _("Downloading Java {}").format(java_version)))
            if progress
            else None,
            timeout=900,
        )

        if progress:
            progress(0.85, _("Unpacking Java {}").format(java_version))
        unpack = ops.extract_archive(self.host, archive, root)
        if not unpack.ok:
            raise SshError(
                _("Could not unpack Java {} on {}: {}").format(java_version, self.host.name, unpack.output)
            )
        self.host.path(archive).unlink(missing_ok=True)

        path = self._find_managed(java_version)
        if not path:
            raise SshError(
                _("Java {} was unpacked on {} but no java binary was found in it.").format(
                    java_version, self.host.name
                )
            )
        ops.make_executable(self.host, path)
        if progress:
            progress(1.0, _("Java {} ready").format(java_version))
        return path
