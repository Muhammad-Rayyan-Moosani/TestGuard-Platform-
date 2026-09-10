"""The sandbox itself: a hardened, network-isolated container driven phase by phase.

The container is started idle and each phase (bootstrap, setup, test) runs as a
separate ``exec``. That shape exists for one reason: dependency installation needs
network access and test execution does not. Holding one container open lets
TestGuard attach a network for setup and *disconnect it* before untrusted test code
runs, which a single ``docker run`` cannot do.

Trust boundary: this module talks to the Docker daemon. The sandbox never does --
the socket is not mounted, no volume is bound, and the container has no route to it.
"""

from __future__ import annotations

import logging
import os
import socket as socket_mod
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.models.networks import Network

from ..config import settings
from ..errors import SandboxError
from ..spec import RESULTS_DIR, WORKSPACE_DIR
from .archive import build_file_archive
from .policy import SandboxPolicy

logger = logging.getLogger(__name__)

LogSink = Callable[[str, str], None]

#: Applied to everything TestGuard creates, so the reaper can find orphans.
LABEL_OWNER = "io.testguard.owner"
LABEL_RUN = "io.testguard.run"
OWNER_VALUE = "testguard"

#: Exit code used for a phase killed by TestGuard's own timeout, matching the
#: convention of coreutils `timeout`.
TIMEOUT_EXIT_CODE = 124


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    timed_out: bool = False
    #: True when the container had to be destroyed, taking its tmpfs (and any
    #: partial results) with it.
    results_lost: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def silence_docker_teardown_noise() -> None:
    """Filter a harmless traceback docker-py prints during socket-based execs.

    To stream stdin into a container, docker-py hijacks the underlying HTTP
    connection and abandons the original ``HTTPResponse``. That object's
    ``__del__`` later tries to flush an already-closed file and raises, which
    Python reports through the unraisable hook as a multi-line traceback in the
    middle of otherwise clean run output.

    Nothing has actually gone wrong, and the object belongs entirely to the client
    library, so the specific failure is filtered out and everything else is passed
    through untouched. Called from the CLI rather than at import time: suppressing
    a global hook is an application's decision to make, not a library's.
    """
    previous = sys.unraisablehook

    def hook(unraisable: sys.UnraisableHookArgs) -> None:
        exc = unraisable.exc_value
        if isinstance(exc, ValueError) and "closed file" in str(exc):
            return
        previous(unraisable)

    sys.unraisablehook = hook


def _candidate_socket_urls() -> list[str]:
    """Docker Desktop on macOS does not use /var/run/docker.sock; try both."""
    home = Path.home()
    return [
        f"unix://{home}/.docker/run/docker.sock",
        "unix:///var/run/docker.sock",
    ]


def get_docker_client() -> docker.DockerClient:
    """Connect to the Docker daemon, tolerating Docker Desktop's socket location."""
    if settings.docker_host:
        return docker.DockerClient(base_url=settings.docker_host)
    if os.environ.get("DOCKER_HOST"):
        return docker.from_env()

    errors: list[str] = []
    for url in _candidate_socket_urls():
        path = url.removeprefix("unix://")
        if not Path(path).exists():
            continue
        try:
            client = docker.DockerClient(base_url=url)
            client.ping()
            return client
        except DockerException as exc:  # pragma: no cover - environment dependent
            errors.append(f"{url}: {exc}")

    try:
        client = docker.from_env()
        client.ping()
        return client
    except DockerException as exc:
        errors.append(str(exc))

    raise SandboxError(
        "cannot reach the Docker daemon -- is Docker running? Tried:\n  "
        + "\n  ".join(errors or _candidate_socket_urls())
    )


class Sandbox:
    """A single hardened container, used as a context manager.

    >>> with Sandbox(client, "python:3.12-slim", run_id="abc") as box:
    ...     box.upload_source(tar_bytes)
    ...     box.run_phase("pytest --junitxml=$TESTGUARD_RESULTS_DIR/unit.xml", timeout=600)
    """

    def __init__(
        self,
        client: docker.DockerClient,
        image: str,
        *,
        run_id: str,
        policy: SandboxPolicy | None = None,
        environment: dict[str, str] | None = None,
        pull: bool = True,
    ) -> None:
        self.client = client
        self.image = image
        self.run_id = run_id
        self.policy = policy or SandboxPolicy()
        self.pull = pull
        self._extra_env = environment or {}
        self._container: Container | None = None
        self._private_net: Network | None = None
        self._egress_net: Network | None = None
        self._token = uuid.uuid4().hex[:10]

    # ---------------------------------------------------------------- lifecycle

    def __enter__(self) -> Sandbox:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()

    @property
    def container(self) -> Container:
        if self._container is None:
            raise SandboxError("sandbox is not started")
        return self._container

    def _labels(self) -> dict[str, str]:
        return {LABEL_OWNER: OWNER_VALUE, LABEL_RUN: self.run_id}

    def _ensure_image(self) -> None:
        try:
            self.client.images.get(self.image)
            return
        except ImageNotFound:
            pass
        if not self.pull:
            raise SandboxError(f"image {self.image!r} is not present locally")
        logger.info("pulling image %s", self.image)
        try:
            self.client.images.pull(self.image)
        except (APIError, ImageNotFound) as exc:
            raise SandboxError(f"could not pull image {self.image!r}: {exc}") from exc

    def start(self) -> None:
        """Create the private network and the container, then bootstrap directories."""
        self._ensure_image()

        # An *internal* network: containers on it can reach each other (the UI lane
        # needs the browser and the app under test) but it has no gateway, so there
        # is no route off the host.
        try:
            self._private_net = self.client.networks.create(
                f"testguard-{self.run_id}-{self._token}",
                driver="bridge",
                internal=True,
                labels=self._labels(),
            )
        except APIError as exc:
            raise SandboxError(f"could not create the sandbox network: {exc}") from exc

        environment = {**self.policy.base_environment(), **self._extra_env}
        kwargs = self.policy.container_kwargs(environment=environment, labels=self._labels())
        kwargs["network"] = self._private_net.name

        try:
            self._container = self.client.containers.create(
                self.image, name=f"testguard-{self.run_id}-{self._token}", **kwargs
            )
            self._container.start()
        except APIError as exc:
            self.cleanup()
            raise SandboxError(f"could not start the sandbox: {exc}") from exc

        # /testguard is a fresh tmpfs; the results directory has to exist before a
        # suite is asked to write into it.
        bootstrap = self._exec(f"mkdir -p {RESULTS_DIR} /testguard/artifacts", deadline=30)
        if not bootstrap.ok:
            raise SandboxError(
                f"sandbox bootstrap failed (exit {bootstrap.exit_code}); "
                f"does image {self.image!r} provide a POSIX shell?"
            )

    def cleanup(self) -> None:
        """Remove the container and networks. Safe to call twice."""
        if self._container is not None:
            try:
                self._container.remove(force=True)
            except (NotFound, APIError) as exc:  # pragma: no cover - best effort
                logger.warning("could not remove sandbox container: %s", exc)
            self._container = None

        for net in (self._egress_net, self._private_net):
            if net is None:
                continue
            try:
                net.remove()
            except (NotFound, APIError) as exc:  # pragma: no cover - best effort
                logger.warning("could not remove sandbox network %s: %s", net.name, exc)
        self._egress_net = None
        self._private_net = None

    # ------------------------------------------------------------------ network

    def attach_egress(self) -> None:
        """Give the sandbox internet access. Only for the setup phase."""
        if self._egress_net is not None:
            return
        try:
            self._egress_net = self.client.networks.create(
                f"testguard-egress-{self.run_id}-{self._token}",
                driver="bridge",
                internal=False,
                labels=self._labels(),
            )
            self._egress_net.connect(self.container)
        except APIError as exc:
            raise SandboxError(f"could not attach the egress network: {exc}") from exc

    def detach_egress(self) -> None:
        """Cut the sandbox off from the network again.

        This runs before untrusted test code executes. If disconnecting fails we
        refuse to continue rather than run the tests with an open network -- failing
        closed is the whole point of the mechanism.
        """
        if self._egress_net is None:
            return
        try:
            self._egress_net.disconnect(self.container, force=True)
            self._egress_net.remove()
        except (NotFound, APIError) as exc:
            raise SandboxError(
                f"could not revoke the sandbox's network access: {exc}. "
                "Refusing to run test code with egress still attached."
            ) from exc
        self._egress_net = None

    def connect(self, network: Network) -> None:
        """Attach an extra service network (the browser, the app under test)."""
        try:
            network.connect(self.container)
        except APIError as exc:
            raise SandboxError(f"could not connect network {network.name}: {exc}") from exc

    # -------------------------------------------------------------------- files

    def _put_stream(self, tar_bytes: bytes, dest: str, *, what: str) -> None:
        """Unpack a tar into the sandbox by piping it to ``tar`` over exec stdin.

        Docker's own copy-in API refuses any container whose rootfs is read-only,
        even when the destination is a writable tmpfs. Rather than give up
        ``read_only`` -- one of the load-bearing parts of the sandbox policy -- the
        archive is streamed to a ``tar`` process inside the container instead.

        A useful side effect: ``tar`` runs as the unprivileged sandbox user, so
        extracted files are owned by that user no matter what the archive claims.
        """
        api = self.client.api
        try:
            exec_id = api.exec_create(
                self.container.id,
                ["/bin/sh", "-c", f"tar -x -f - -C {dest}"],
                stdin=True,
                user=self.policy.user,
            )["Id"]
            sock = api.exec_start(exec_id, socket=True, demux=False)
        except APIError as exc:
            raise SandboxError(f"could not open a stream to unpack {what}: {exc}") from exc

        raw = getattr(sock, "_sock", sock)
        try:
            raw.sendall(tar_bytes)
            # tar reads until EOF, which only arrives when the write side closes.
            raw.shutdown(socket_mod.SHUT_WR)
            while raw.recv(65536):
                pass
        except OSError as exc:
            raise SandboxError(f"could not stream {what} into the sandbox: {exc}") from exc
        # Deliberately not closed here. docker-py hands back a socket that is
        # owned by the underlying HTTP response; closing it directly leaves that
        # response with a dead file object, which then raises from __del__ at an
        # arbitrary later moment. Letting the response own the lifecycle keeps the
        # teardown quiet.

        exit_code = api.exec_inspect(exec_id).get("ExitCode")
        if exit_code:
            raise SandboxError(
                f"unpacking {what} failed with exit code {exit_code}; "
                f"does image {self.image!r} provide tar?"
            )

    def upload_source(self, tar_bytes: bytes, *, path: str = WORKSPACE_DIR) -> None:
        """Unpack a source tar into the sandbox."""
        self._put_stream(tar_bytes, path, what="project source")

    def download(self, path: str) -> list[bytes] | None:
        """Fetch a directory back out of the sandbox as a tar stream.

        Uses ``tar`` over exec rather than Docker's copy-out API, mirroring
        :meth:`_put_stream`. Docker's own endpoint resolves paths through the
        container's rootfs and returns 404 for anything living on a tmpfs mount --
        which is every writable path in this sandbox by design. Running tar inside
        the container sees the real mount namespace and simply works.

        Returns ``None`` when the path does not exist, which is an ordinary outcome:
        a suite that crashed before writing anything has no results to collect.
        """
        api = self.client.api
        parent, _, name = path.rstrip("/").rpartition("/")
        parent = parent or "/"
        try:
            exec_id = api.exec_create(
                self.container.id,
                ["/bin/sh", "-c", f"tar -c -C {parent} {name}"],
                user=self.policy.user,
            )["Id"]
            stream = api.exec_start(exec_id, stream=True, demux=True)
            chunks = [stdout for stdout, _stderr in stream if stdout]
            exit_code = api.exec_inspect(exec_id).get("ExitCode")
        except APIError as exc:
            raise SandboxError(f"could not collect {path} from the sandbox: {exc}") from exc

        if exit_code or not chunks:
            return None
        return chunks

    # -------------------------------------------------------------------- exec

    def run_phase(
        self,
        command: str,
        *,
        timeout: int,
        on_log: LogSink | None = None,
        label: str = "phase",
    ) -> ExecResult:
        """Run one phase of a suite, streaming output to *on_log* as it happens.

        The command is written into the sandbox as a script and executed under the
        image's own ``timeout`` where one exists. That matters for more than tidiness:
        killing the container to enforce a deadline would tear down its tmpfs and
        take any partial JUnit output with it, so a suite that hangs would report
        nothing at all. Letting the process die inside a container that stays up
        keeps whatever results it managed to write.
        """
        script_name = f"phase-{label}-{uuid.uuid4().hex[:8]}.sh"
        script_path = f"/testguard/{script_name}"
        body = (
            "#!/bin/sh\n"
            'export PATH="$HOME/.local/bin:$PWD/node_modules/.bin:$PATH"\n'
            f"{command}\n"
        )
        self._put_stream(
            build_file_archive(script_name, body), "/testguard", what=f"the {label} script"
        )

        guarded = (
            f'if command -v timeout >/dev/null 2>&1; then '
            f'timeout -k 5 {timeout} /bin/sh {script_path}; '
            f'else /bin/sh {script_path}; fi'
        )
        # Backstop: if the image has no `timeout`, or the process ignores signals,
        # the outer deadline kills the container. Partial results are lost in that
        # case, which is why the in-container guard is preferred.
        return self._exec(guarded, deadline=timeout + 15, on_log=on_log, expected_timeout=timeout)

    def _exec(
        self,
        command: str,
        *,
        deadline: int,
        on_log: LogSink | None = None,
        expected_timeout: int | None = None,
    ) -> ExecResult:
        api = self.client.api
        try:
            exec_id = api.exec_create(
                self.container.id,
                ["/bin/sh", "-c", command],
                workdir=WORKSPACE_DIR,
                user=self.policy.user,
            )["Id"]
            stream = api.exec_start(exec_id, stream=True, demux=True)
        except APIError as exc:
            raise SandboxError(f"could not start a sandbox process: {exc}") from exc

        finished = threading.Event()

        def pump() -> None:
            try:
                for stdout_chunk, stderr_chunk in stream:
                    if on_log is None:
                        continue
                    for name, chunk in (("stdout", stdout_chunk), ("stderr", stderr_chunk)):
                        if not chunk:
                            continue
                        for line in chunk.decode("utf-8", "replace").splitlines():
                            on_log(name, line)
            except Exception as exc:  # pragma: no cover - stream torn down by kill()
                logger.debug("log pump ended: %s", exc)
            finally:
                finished.set()

        pump_thread = threading.Thread(target=pump, name=f"tg-logs-{self._token}", daemon=True)
        pump_thread.start()

        # The stream blocks on read, so the deadline can only be enforced from
        # outside it: wait here, and kill the container to unblock the reader.
        if not finished.wait(deadline):
            if on_log is not None:
                on_log("stderr", f"[testguard] hard timeout after {deadline}s -- killing sandbox")
            try:
                self.container.kill()
            except (NotFound, APIError) as exc:  # pragma: no cover - best effort
                logger.warning("could not kill timed-out sandbox: %s", exc)
            pump_thread.join(timeout=5)
            return ExecResult(exit_code=TIMEOUT_EXIT_CODE, timed_out=True, results_lost=True)

        pump_thread.join(timeout=5)
        try:
            exit_code = api.exec_inspect(exec_id).get("ExitCode")
        except APIError:  # pragma: no cover - container gone
            exit_code = None
        code = exit_code if exit_code is not None else 1
        timed_out = expected_timeout is not None and code in (TIMEOUT_EXIT_CODE, 137)
        return ExecResult(exit_code=code, timed_out=timed_out)
