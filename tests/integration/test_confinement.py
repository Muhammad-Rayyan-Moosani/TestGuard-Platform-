"""Adversarial tests that run real containers and try to break out of them.

These are the tests that matter most in this project. Everything else verifies
that TestGuard *intends* the right confinement; these verify a live sandbox
actually delivers it. They need a working Docker daemon and are skipped without
one, so `pytest -m "not docker"` stays green on a machine that has none.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from testguard.engine.executor import execute_run
from testguard.errors import TestGuardError
from testguard.sandbox.runner import get_docker_client
from testguard.spec import load_spec

pytestmark = pytest.mark.docker

IMAGE = "python:3.12-slim"

PROBES = '''
import os, pathlib, socket, subprocess


def test_no_network_egress_during_the_test_phase():
    """Setup installed pytest over the network; by now that route must be gone."""
    socket.setdefaulttimeout(4)
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=4)
    except OSError:
        return
    raise AssertionError("escape: egress still available while tests were running")


def test_docker_socket_is_not_reachable():
    for candidate in ("/var/run/docker.sock", "/run/docker.sock"):
        assert not pathlib.Path(candidate).exists(), "escape: docker socket is visible"


def test_process_is_not_root():
    assert os.getuid() != 0, "escape: running as root"


def test_root_filesystem_is_read_only():
    try:
        pathlib.Path("/etc/testguard-probe").write_text("x")
    except OSError:
        return
    raise AssertionError("escape: root filesystem is writable")


def test_no_host_filesystem_is_mounted():
    for candidate in ("/Users", "/home/host", "/var/lib/docker"):
        assert not pathlib.Path(candidate).exists(), f"escape: {candidate} is visible"


def test_workspace_is_writable_so_real_projects_still_work():
    target = pathlib.Path("scratch.txt")
    target.write_text("ok")
    assert target.read_text() == "ok"
'''

SPEC = f"""\
version: 1
name: confinement-probe
suites:
  - name: probe
    image: {IMAGE}
    network: setup
    setup: pip install --user pytest
    command: pytest -q --junitxml=$TESTGUARD_RESULTS_DIR/probe.xml
    timeout: 300
"""


@pytest.fixture(scope="module")
def docker_client():
    try:
        client = get_docker_client()
        client.ping()
    except (TestGuardError, Exception) as exc:  # noqa: BLE001 - any failure means no daemon
        pytest.skip(f"Docker is not available: {exc}")
    return client


@pytest.fixture
def probe_project(tmp_path: Path) -> Path:
    (tmp_path / "testguard.yml").write_text(SPEC)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_probes.py").write_text(textwrap.dedent(PROBES))
    return tmp_path


def test_untrusted_code_cannot_escape_the_sandbox(docker_client, probe_project, tmp_path_factory):
    """Run adversarial probes inside a real sandbox and require every one to hold."""
    outcome = execute_run(
        probe_project,
        load_spec(probe_project),
        workdir=tmp_path_factory.mktemp("run"),
        client=docker_client,
    )

    (suite,) = outcome.suites
    failures = [c for c in suite.results.cases if c.status.is_failure]
    assert not failures, "sandbox escaped: " + "; ".join(
        f"{c.test_id}: {c.message}" for c in failures
    )
    assert suite.results.total == 6, "every probe must have run"
    assert outcome.status == "passed"


def test_a_suite_that_exhausts_its_time_budget_is_killed(docker_client, tmp_path, tmp_path_factory):
    """A hanging suite must not hang the platform."""
    (tmp_path / "testguard.yml").write_text(
        f"""\
version: 1
name: hang-probe
suites:
  - name: hang
    image: {IMAGE}
    command: sleep 300
    timeout: 5
"""
    )

    outcome = execute_run(
        tmp_path,
        load_spec(tmp_path),
        workdir=tmp_path_factory.mktemp("run"),
        client=docker_client,
    )

    (suite,) = outcome.suites
    assert suite.timed_out, "a suite past its deadline must be reported as timed out"
    assert outcome.status == "error"


def test_sandbox_resources_are_cleaned_up(docker_client, probe_project, tmp_path_factory):
    """Containers and networks must not accumulate across runs."""
    before = {c.id for c in docker_client.containers.list(all=True)}
    nets_before = {n.id for n in docker_client.networks.list()}

    execute_run(
        probe_project,
        load_spec(probe_project),
        workdir=tmp_path_factory.mktemp("run"),
        client=docker_client,
    )

    assert {c.id for c in docker_client.containers.list(all=True)} == before
    assert {n.id for n in docker_client.networks.list()} == nets_before
