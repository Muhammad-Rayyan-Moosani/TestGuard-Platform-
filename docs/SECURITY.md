# Security model

TestGuard executes code it did not write and cannot vet. This document states
plainly what the sandbox stops, what it does not, and where the boundary sits.

## Trust boundary

```
┌─ TRUSTED ──────────────────────────────────────────┐
│ CLI / API / worker   — holds the Docker socket     │
│ Result parsing, regression analysis, persistence   │
└──────────────────────┬─────────────────────────────┘
                       │ creates, drives, destroys
┌─ UNTRUSTED ──────────▼─────────────────────────────┐
│ Sandbox container    — the project's code and its  │
│                        dependencies                │
└────────────────────────────────────────────────────┘
```

The single most important property: **the sandbox never sees the Docker socket.**
The worker holds it and drives the sandbox from outside. No bind mount is ever
created, so there is no path from inside the container to the daemon, and no
`docker-in-docker` privilege escalation.

## What is enforced

Every control below is set in [`sandbox/policy.py`](../src/testguard/sandbox/policy.py)
and asserted by [`tests/test_sandbox_policy.py`](../tests/test_sandbox_policy.py):

| Control | Setting | Stops |
|---|---|---|
| User | uid 10001, never 0 | root-only syscalls, most privilege escalation |
| Capabilities | `--cap-drop ALL` | raw sockets, mount, ptrace of other processes |
| Privilege escalation | `no-new-privileges` | setuid binaries elevating mid-run |
| Root filesystem | read-only | tampering with the image, persistence between phases |
| Writable paths | tmpfs only, size-capped | filling the host disk |
| Memory | `mem_limit` == `memswap_limit` | swap thrashing; OOM kills the container instead |
| CPU | `nano_cpus` | one run starving the host |
| Processes | `pids_limit` | fork bombs |
| Files | `fsize`, `nofile` ulimits | disk and descriptor exhaustion |
| Network | internal bridge, no gateway | egress, reaching host services |
| Host filesystem | no bind mounts at all | reading host files, reaching the Docker socket |
| Wall clock | per-phase timeout, then kill | hangs |

These are verified against a live container, not just asserted in configuration —
see [`tests/integration/test_confinement.py`](../tests/integration/test_confinement.py),
which runs adversarial probes inside a real sandbox and fails if any escapes.

## Network: the interesting case

Dependency installation needs the network. Test execution does not. Granting both
because the first needs it would hand untrusted code an open socket for the entire
run.

So `network: setup` runs the install phase with an egress network attached, then
**disconnects it before the test command starts**. This is why the sandbox is a
long-lived container driven by separate `exec` calls rather than a single
`docker run` — a one-shot container cannot change its network partway through.

If disconnection fails, the run aborts. It fails closed, never open.

| Mode | Setup phase | Test phase |
|---|---|---|
| `none` (default) | no network | no network |
| `setup` | egress | **revoked** |
| `full` | egress | egress — only for code you trust |

## What this does NOT protect against

Stated directly, because a security document that only lists strengths is
marketing:

1. **Container escape via a kernel vulnerability.** Standard containers share the
   host kernel. A kernel-level exploit defeats every control in the table above.
   Set `TESTGUARD_SANDBOX_RUNTIME=runsc` on a host with [gVisor](https://gvisor.dev)
   installed to get a real syscall boundary. It is not available on Docker Desktop
   for macOS, so **local development runs with weaker isolation than a Linux
   deployment**. `testguard doctor` tells you which you have.
2. **Side channels.** No mitigation for Spectre-class attacks or timing leaks
   between containers.
3. **Malicious images.** `image:` in a spec is pulled and trusted to be what it
   claims. Pin digests for anything sensitive.
4. **Resource exhaustion of the daemon itself.** Limits are per-container; many
   concurrent runs can still overwhelm a host. Concurrency limits belong in the
   worker tier.
5. **`network: full`.** Opting into it opts out of the main network control.

## Handling secrets

The sandbox is given a deliberately minimal environment and never inherits the
host's. Spec files are rejected outright if an `env:` key looks like a credential
(`*SECRET*`, `*TOKEN*`, `*PASSWORD*`, `*API_KEY*`).

`.git` is excluded from every upload — not for size, but because `.git/config`
routinely contains credentialed remote URLs.

**If a test needs a real credential, TestGuard is the wrong tool.** There is no
supported way to hand a secret to untrusted code and still call the result
sandboxed.

## Reporting

Found a way out? Open an issue describing the escape. Adversarial tests that fail
against the current sandbox are the most useful contribution this project can
receive.
