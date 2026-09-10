"""The confinement rules applied to every sandbox container.

This module is the single place where "how locked down is untrusted code" is
decided. It produces Docker create arguments and nothing else, so the policy can
be unit tested without a Docker daemon.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import settings
from ..spec import ARTIFACTS_DIR, RESULTS_DIR, SANDBOX_HOME, WORKSPACE_DIR

#: Numeric uid:gid the code under test runs as. Numeric on purpose -- it works even
#: in images that have no matching /etc/passwd entry, and it is never 0.
SANDBOX_USER = "10001:10001"
SANDBOX_UID = 10001
SANDBOX_GID = 10001

#: Directories that must be writable. Everything else is a read-only rootfs.
#:
#: ``exec`` is set explicitly and on purpose. Docker mounts every tmpfs ``noexec``
#: by default, which silently breaks any project whose test runner lives on one of
#: these paths -- pip's ``--user`` console scripts and ``node_modules/.bin`` shims
#: both do, and the failure surfaces as a bare "Permission denied" that looks
#: nothing like its cause. ``nosuid`` and ``nodev`` are the flags doing real
#: containment work here; ``noexec`` adds little when the code under test is
#: already free to execute anything the image ships.
TMPFS_FLAGS = "rw,exec,nosuid,nodev,mode=1777"


@dataclass(frozen=True)
class SandboxPolicy:
    """Resource and privilege limits for one sandbox container."""

    memory_mb: int = field(default_factory=lambda: settings.sandbox_memory_mb)
    cpus: float = field(default_factory=lambda: settings.sandbox_cpus)
    pids_limit: int = field(default_factory=lambda: settings.sandbox_pids_limit)
    tmpfs_mb: int = field(default_factory=lambda: settings.sandbox_tmpfs_mb)
    nofile_limit: int = 4096
    fsize_mb: int = 512
    read_only_rootfs: bool = True
    drop_all_capabilities: bool = True
    no_new_privileges: bool = True
    user: str = SANDBOX_USER
    #: Set to "runsc" where gVisor is installed, for a real kernel boundary rather
    #: than a namespace one. Unavailable on Docker Desktop for macOS; see
    #: docs/SECURITY.md for what that costs.
    runtime: str | None = field(default_factory=lambda: settings.sandbox_runtime)

    def tmpfs_mounts(self) -> dict[str, str]:
        """Writable tmpfs mounts, sized so a runaway test cannot fill the host disk."""
        size = f"size={self.tmpfs_mb}m"
        home_size = f"size={max(self.tmpfs_mb // 2, 64)}m"
        return {
            WORKSPACE_DIR: f"{TMPFS_FLAGS},{size}",
            "/tmp": f"{TMPFS_FLAGS},{size}",
            SANDBOX_HOME: f"{TMPFS_FLAGS},{home_size}",
            "/testguard": f"{TMPFS_FLAGS},{home_size}",
        }

    def container_kwargs(
        self, *, environment: dict[str, str], labels: dict[str, str]
    ) -> dict[str, Any]:
        """Build the keyword arguments for ``docker.containers.create``.

        Everything dangerous is switched off here rather than at the call site, so
        there is exactly one function to audit.
        """
        from docker.types import Ulimit  # imported lazily so tests need no daemon

        kwargs: dict[str, Any] = {
            # Keep the container alive and idle; phases run as execs so TestGuard
            # can attach and detach a network between setup and test execution.
            "entrypoint": ["tail", "-f", "/dev/null"],
            "command": None,
            "detach": True,
            "init": True,
            "user": self.user,
            "working_dir": WORKSPACE_DIR,
            "environment": environment,
            "labels": labels,
            "hostname": "sandbox",
            "network_disabled": False,
            "read_only": self.read_only_rootfs,
            "tmpfs": self.tmpfs_mounts(),
            "mem_limit": f"{self.memory_mb}m",
            # Equal swap limit means no swap: a memory-hungry test is killed rather
            # than allowed to thrash the host.
            "memswap_limit": f"{self.memory_mb}m",
            "nano_cpus": int(self.cpus * 1_000_000_000),
            "pids_limit": self.pids_limit,
            "ulimits": [
                Ulimit(name="nofile", soft=self.nofile_limit, hard=self.nofile_limit),
                Ulimit(
                    name="fsize",
                    soft=self.fsize_mb * 1024 * 1024,
                    hard=self.fsize_mb * 1024 * 1024,
                ),
            ],
            # No bind mounts, ever. Source is streamed in as a tar and results are
            # streamed out the same way, so the sandbox has no view of the host
            # filesystem and no path to the Docker socket.
            "volumes": {},
            "privileged": False,
        }

        if self.drop_all_capabilities:
            kwargs["cap_drop"] = ["ALL"]
        if self.no_new_privileges:
            kwargs["security_opt"] = ["no-new-privileges:true"]
        if self.runtime:
            kwargs["runtime"] = self.runtime

        return kwargs

    def base_environment(self) -> dict[str, str]:
        """Environment given to the sandbox.

        Intentionally tiny. The host's environment is never inherited, because the
        host's environment is where credentials live.
        """
        return {
            "HOME": SANDBOX_HOME,
            "CI": "true",
            "TESTGUARD": "1",
            "TESTGUARD_RESULTS_DIR": RESULTS_DIR,
            "TESTGUARD_ARTIFACTS_DIR": ARTIFACTS_DIR,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_ROOT_USER_ACTION": "ignore",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        }
