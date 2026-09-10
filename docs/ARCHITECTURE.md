# Architecture

## The idea

A test run that reports "37 passed, 2 failed" is not actionable. The question
someone actually has is *"did my change break something that used to work?"* —
which needs history, a stable identity per test, and a way to tell a real
regression from a flaky test having a bad day.

TestGuard is built around that question. Running the tests is the easy part; the
engine exists to make the result mean something.

## Shape

```
        ┌──────────────┐
        │ testguard CLI│  (built first — proves the engine with no web tier)
        └──────┬───────┘
               │
        ┌──────▼───────────────────────────────────┐
        │ engine.executor                          │
        │   spec → sandbox → JUnit → regressions   │
        └──┬────────────┬──────────────┬───────────┘
           │            │              │
    ┌──────▼─────┐ ┌────▼──────┐ ┌─────▼─────────┐
    │ sandbox/   │ │ core/     │ │ db/           │
    │ policy     │ │ junit     │ │ models, store │
    │ runner     │ │ regression│ │ baselines     │
    │ archive    │ └───────────┘ └───────────────┘
    └────────────┘
```

Nothing in `engine` or `core` imports a web framework, a queue, or a database.
That is what lets the same `execute_run` back the CLI today and a Celery worker
later without being rewritten.

## Language-agnostic by contract

TestGuard does not integrate with pytest, or jest, or WebdriverIO. A project
declares an image and a command, and promises to leave JUnit XML behind:

```yaml
suites:
  - name: unit
    image: python:3.12-slim
    network: setup
    setup: pip install --user -r requirements.txt pytest
    command: pytest --junitxml=$TESTGUARD_RESULTS_DIR/unit.xml
```

The contract inside the sandbox:

| Path | Meaning |
|---|---|
| `/workspace` | project source, writable |
| `$TESTGUARD_RESULTS_DIR` | JUnit XML goes here — this is the only required output |
| `$TESTGUARD_ARTIFACTS_DIR` | screenshots, videos, traces |

Every mainstream framework can emit JUnit XML, so supporting a new language is a
config change rather than a code change. The cost is real and worth naming: rerun
granularity is the whole suite, because TestGuard cannot know how to ask an
arbitrary runner to re-run one test.

## Why the sandbox is a long-lived container

The obvious design is one `docker run` per suite. It cannot express the thing that
matters most: setup needs network access and tests must not have it.

So the container starts idle (`tail -f /dev/null`) and each phase runs as a
separate `exec`. Between the setup and test phases, the egress network is
disconnected. See [SECURITY.md](SECURITY.md).

Two consequences worth knowing about, both discovered by running it rather than by
reasoning about it:

- **Docker refuses `put_archive` into a container with a read-only rootfs**, even
  when the target is a writable tmpfs. Source is therefore streamed to a `tar`
  process over `exec` stdin, which keeps the read-only policy intact.
- **Docker's copy-*out* API 404s on tmpfs paths**, because it resolves through the
  container's rootfs. Results come back the same way they went in: `tar` over
  `exec`. The symmetry is a consequence, not a preference.

The image must therefore provide `/bin/sh` and `tar`. Practically every real image
does.

## Regression analysis

Comparison is against **the last fully green run**, not the previous run. If the
previous run was itself broken, every later run reports "no new failures" and the
breakage silently becomes the norm.

| Signal | Rule |
|---|---|
| New failure | passed in baseline, fails now |
| Fixed | failed in baseline, passes now |
| Flaky | inconsistent across reruns of the same code |
| Perf regression | duration > median of recent runs × 1.5 |

Two decisions that shape the output more than they look like they should:

**Flaky tests are reported but do not fail the build.** A test that cannot make up
its mind is a defect in the test, not evidence that this change broke anything.
Blocking on flakes teaches people to ignore the tool, and a tool that is ignored
catches nothing.

**Duration baselines use the median, not a mean or a high percentile.** p95 of a
ten-run window *is* the slowest run, so one noisy CI node would raise the bar
permanently and mask the regressions this is meant to catch. Tolerance for jitter
lives in the explicit `× 1.5` multiplier instead. (A unit test asserting exactly
this caught the original percentile implementation getting it wrong.)

## Test identity

Regression detection is a join on `test_id`, so that key must stay stable across
runs of unchanged code. It is `classname::name`, which pytest, jest and WDIO all
populate consistently — never file order or index, which shift whenever a test is
added above another.

## Data model

```
projects ──< runs ──< suites
                 └──< test_cases   (test_id, status, duration_ms, flaky)
```

`test_cases` is the table that earns its keep: every trend, baseline and stability
score is a query over it, always filtered by `test_id` first — hence the composite
index.

Schema is currently created with `create_all`. That is fine while it is young and
should become Alembic migrations before it holds data anyone cares about.

## Build order

- [x] **Phase 1 — engine.** Sandbox, JUnit ingestion, regression analysis, history,
      CLI. Adversarial confinement tests against live containers.
- [ ] **Phase 2 — live streaming.** Redis Streams (not pub/sub — the dashboard must
      be able to join mid-run and replay the backlog), FastAPI WebSocket fan-out.
      `RunEvent` already exists for exactly this; the CLI printer and the Redis
      publisher are two sinks for one stream.
- [ ] **Phase 3 — API + React dashboard.** Run list, live run view, per-test trends.
- [ ] **Phase 4 — UI lane.** Selenium container plus the app under test on the run's
      private network; screenshots and video on failure.
- [ ] **Phase 5 — perf metrics + GitHub integration.** CDP timings, PR status checks.

## Layout

```
src/testguard/
├── spec.py          testguard.yml → validated ProjectSpec
├── config.py        environment-sourced settings
├── core/
│   ├── junit.py     JUnit XML → normalized TestCaseResult
│   └── regression.py baseline diff, flake classification, perf
├── sandbox/
│   ├── policy.py    every confinement decision, in one auditable place
│   ├── runner.py    the container lifecycle and phase execution
│   ├── archive.py   tar in/out, hardened against traversal
│   └── reaper.py    orphan cleanup after a crashed worker
├── engine/
│   ├── events.py    RunEvent — one stream, many sinks
│   └── executor.py  orchestration
├── db/              models, session, history queries
└── cli/main.py      the user-facing surface
```
