"""Confinement tests.

These assert the security posture directly. If someone loosens the sandbox later,
these fail loudly rather than the change slipping through in a diff.
"""

from testguard.sandbox.policy import SandboxPolicy
from testguard.spec import SANDBOX_HOME, WORKSPACE_DIR


def kwargs(policy=None):
    policy = policy or SandboxPolicy()
    return policy.container_kwargs(environment={}, labels={})


def test_container_runs_as_a_non_root_user():
    assert kwargs()["user"] == "10001:10001"


def test_all_capabilities_are_dropped():
    assert kwargs()["cap_drop"] == ["ALL"]


def test_privilege_escalation_is_blocked():
    assert "no-new-privileges:true" in kwargs()["security_opt"]
    assert kwargs()["privileged"] is False


def test_root_filesystem_is_read_only():
    assert kwargs()["read_only"] is True


def test_no_host_paths_are_mounted():
    """The one that matters most: no bind mounts means no path to the Docker socket."""
    assert kwargs()["volumes"] == {}


def test_writable_paths_are_tmpfs_and_size_capped():
    tmpfs = kwargs()["tmpfs"]

    assert set(tmpfs) == {WORKSPACE_DIR, "/tmp", SANDBOX_HOME, "/testguard"}
    for options in tmpfs.values():
        assert "size=" in options, "an unbounded tmpfs can exhaust host memory"
        assert "nosuid" in options
        assert "nodev" in options
        # Docker defaults tmpfs to noexec, which breaks pip --user console scripts
        # and node_modules/.bin. It has to be countered explicitly.
        assert "exec" in options and "noexec" not in options


def test_swap_is_disabled_so_memory_limits_actually_bite():
    k = kwargs(SandboxPolicy(memory_mb=512))
    assert k["mem_limit"] == "512m"
    assert k["memswap_limit"] == "512m"


def test_cpu_and_pid_limits_are_applied():
    k = kwargs(SandboxPolicy(cpus=2.0, pids_limit=64))
    assert k["nano_cpus"] == 2_000_000_000
    assert k["pids_limit"] == 64, "a pid cap is what stops a fork bomb"


def test_file_size_and_descriptor_limits_are_set():
    names = {u["Name"] for u in kwargs()["ulimits"]}
    assert {"nofile", "fsize"} <= names


def test_gvisor_runtime_is_used_when_configured():
    assert "runtime" not in kwargs(SandboxPolicy(runtime=None))
    assert kwargs(SandboxPolicy(runtime="runsc"))["runtime"] == "runsc"


def test_container_starts_idle_so_phases_can_be_driven_separately():
    """Holding the container open is what lets egress be revoked between phases."""
    assert kwargs()["entrypoint"] == ["tail", "-f", "/dev/null"]
    assert kwargs()["detach"] is True


def test_base_environment_carries_no_host_state():
    env = SandboxPolicy().base_environment()

    assert env["HOME"] == SANDBOX_HOME
    assert env["TESTGUARD_RESULTS_DIR"].startswith("/testguard")
    assert not any(
        k in env for k in ("PATH", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN", "USER")
    ), "the host environment must never leak into the sandbox"
