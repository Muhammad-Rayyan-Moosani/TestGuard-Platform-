# TestGuard Platform 🛡️

An automated engine for unit and regression testing that runs untrusted code in a
hardened sandbox, normalizes the results, and tells you what actually *changed*.

> **Status: Phase 1 complete.** The engine, sandbox and CLI work end to end and are
> covered by tests — including adversarial ones that try to escape a live sandbox.
> The React dashboard and live log streaming are next; see the
> [build order](docs/ARCHITECTURE.md#build-order).

## Why

"37 passed, 2 failed" is not actionable. The question you actually have is *did my
change break something that used to work?* Answering it needs run history, a stable
identity per test, and the judgement to tell a real regression from a flaky test
having a bad day.

```
1 new failure(s) (passed in baseline, failing now)
  ✗ tests.test_calculator::test_subtract
1 fixed
  ✓ tests.test_api::test_timeout_retry
2 slower than baseline
  ▲ tests.test_reports::test_monthly  120ms → 480ms (4.0x)
1 flaky (inconsistent across reruns; not counted as regressions)
  ~ tests.test_queue::test_ordering
```

## Quick start

```bash
pip install -e ".[dev]"
testguard doctor                      # check Docker, report isolation level
testguard run examples/demo-python    # first run becomes the baseline
```

Then break something and watch it get caught:

```bash
sed -i '' 's/^BROKEN = False/BROKEN = True/' examples/demo-python/src/calculator.py
testguard run examples/demo-python    # exits 1, names the newly failing test
```

## Configuration

TestGuard doesn't integrate with your test framework — it runs your command in a
container and reads the JUnit XML you leave behind. Any language, one contract.

```yaml
# testguard.yml
version: 1
name: my-service

suites:
  - name: unit
    image: python:3.12-slim
    network: setup          # egress during setup, revoked before tests run
    setup: pip install --user -r requirements.txt pytest
    command: pytest --junitxml=$TESTGUARD_RESULTS_DIR/unit.xml
    timeout: 600
```

| Inside the sandbox | |
|---|---|
| `/workspace` | your source, writable |
| `$TESTGUARD_RESULTS_DIR` | leave JUnit XML here — the only required output |
| `$TESTGUARD_ARTIFACTS_DIR` | screenshots, videos, traces |

## The sandbox

Untrusted code runs with no root, no capabilities, a read-only filesystem, no host
mounts, capped memory/CPU/pids, and **no network**.

The part worth explaining: dependency installation needs the network and test
execution does not. `network: setup` attaches egress for the setup phase and
**disconnects it before your test command runs** — which is why a sandbox is a
long-lived container driven by separate `exec` calls rather than one `docker run`.
If the disconnect fails, the run aborts rather than proceeding with an open socket.

The Docker socket is never mounted into the sandbox. The worker holds it and drives
the container from outside.

This is verified, not just asserted — `tests/integration/test_confinement.py` runs
adversarial probes inside a real container and fails the build if any escapes.
Full model, including **what it does not protect against**, in
[docs/SECURITY.md](docs/SECURITY.md).

## Commands

```bash
testguard run [PATH]        # run suites, diff against baseline; exit 1 on regression
testguard history [PATH]    # recent runs
testguard validate [PATH]   # check testguard.yml without running anything
testguard doctor            # Docker connectivity and isolation level
testguard init [PATH]       # write a starter config
testguard reap-orphans      # clean up after an interrupted worker
```

Useful flags: `-v` streams sandbox output live, `--reruns N` re-runs a failing suite
to identify flakes, `--suite NAME` narrows the run.

Exit codes: `0` clean · `1` failure or regression · `2` the run could not execute.

## Development

```bash
pytest -m "not docker"   # fast unit tests, no daemon needed
pytest                   # everything, including live sandbox escape tests
ruff check . && mypy
```

## Stack

Python 3.11+ · Docker · SQLAlchemy 2.0 · Typer · Rich.
FastAPI, Redis Streams and a React dashboard arrive in phases 2–3.

Architecture and design rationale: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
