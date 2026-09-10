"""Cleanup for sandbox resources that outlived their run.

The normal path removes a container and its networks in ``Sandbox.cleanup``. This
exists for the abnormal one: a worker killed mid-run, a daemon restart, a crash
between create and start. Without it, orphaned containers hold memory and orphaned
networks exhaust Docker's address pool -- which fails *new* runs with an error that
points nowhere near the actual cause.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import docker
from docker.errors import APIError, NotFound

from .runner import LABEL_OWNER, OWNER_VALUE

logger = logging.getLogger(__name__)

#: Grace period before an object is considered abandoned. Long enough that a slow
#: but healthy run is never reaped out from under itself.
DEFAULT_MAX_AGE_S = 4 * 60 * 60


@dataclass
class ReapReport:
    containers: list[str]
    networks: list[str]

    @property
    def total(self) -> int:
        return len(self.containers) + len(self.networks)

    def __str__(self) -> str:
        if not self.total:
            return "nothing to reap"
        return f"reaped {len(self.containers)} container(s), {len(self.networks)} network(s)"


def _age_of(created: str | None) -> float:
    """Seconds since an ISO-8601 Docker timestamp, or 0 when it cannot be read."""
    if not created:
        return 0.0
    try:
        # Docker returns nanosecond precision, which datetime cannot parse directly.
        head, _, tail = created.partition(".")
        cleaned = f"{head}Z" if tail else created
        parsed = time.strptime(cleaned, "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError):
        return 0.0
    return max(0.0, time.time() - time.mktime(parsed) + time.timezone)


def reap(
    client: docker.DockerClient | None = None,
    *,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    dry_run: bool = False,
) -> ReapReport:
    """Remove TestGuard containers and networks older than *max_age_s*.

    Only objects carrying TestGuard's own label are touched, so this can never
    disturb anything else running on the host.
    """
    from .runner import get_docker_client  # local import keeps module import cheap

    client = client or get_docker_client()
    label_filter = {"label": f"{LABEL_OWNER}={OWNER_VALUE}"}
    report = ReapReport(containers=[], networks=[])

    for container in client.containers.list(all=True, filters=label_filter):
        if _age_of(container.attrs.get("Created")) < max_age_s:
            continue
        report.containers.append(container.name)
        if dry_run:
            continue
        try:
            container.remove(force=True)
        except (NotFound, APIError) as exc:
            logger.warning("could not reap container %s: %s", container.name, exc)

    for network in client.networks.list(filters=label_filter):
        if _age_of(network.attrs.get("Created")) < max_age_s:
            continue
        # A network still holding containers belongs to a run that is alive.
        if network.attrs.get("Containers"):
            continue
        report.networks.append(network.name)
        if dry_run:
            continue
        try:
            network.remove()
        except (NotFound, APIError) as exc:
            logger.warning("could not reap network %s: %s", network.name, exc)

    return report
