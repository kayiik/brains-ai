# Brains

Brains is a local-first control plane for coordinating AI coding agents through shared
Workspaces, durable work, local mailboxes, and human approvals.

Agent tools run in isolation: each has its own process, its own history, and a partial
view of the work. Brains gives them somewhere shared — so two agents can split work
without colliding, a restarted tool can resume real context instead of a transcript, and
you keep the decisions that need a human.

Brains is alpha software for one local operator. Everything runs on your machine against
a local SQLite database. By default there is no account, no telemetry, and no external
service. Optional owner-approved ASK email notifications use your configured SMTP service;
see [setup and consent](docs/OPERATIONS.md#optional-ask-email-notifications).

## Install and run

Brains requires Python 3.11 or 3.12.

> **Install the version this README describes.** The current Brains is
> `2.0.0a1`, published as a pre-release. A plain `pipx install brains-ai`
> does **not** install it: PyPI's latest *stable* `brains-ai` is `1.6.0`, a
> legacy release from this project's previous repository lineage, which does
> not contain the v2 control plane described below. Install the pre-release
> explicitly:

```text
python -m pip install --user pipx
python -m pipx ensurepath
pipx install --pip-args="--pre" "brains-ai==2.0.0a1"
```

Or with plain pip:

```text
python -m pip install --pre "brains-ai==2.0.0a1"
```

Verify the install before continuing: `brains-ai --version` must print
`2.0.0a1`. If it prints `1.6.0`, you have the legacy package, not this one.

Initialize a Workspace, connect your agent tools, and run the service:

```text
cd <project>
brains-ai setup --path .
brains-ai wire
brains-ai serve-all
```

Open `http://127.0.0.1:8787/app`. Keep the generated admin key private.

If ports 8787 or 9877 are already in use on your machine, `serve-all` waits
in a degraded state instead of starting: pass `--gateway-port` and
`--mcp-port` to `brains-ai serve-all` to use different ports, and open
`/app` on the gateway port you chose.

Wiring edits only the managed entry in each tool's configuration. Your formatting and
unrelated keys are preserved, and `brains-ai unwire` restores the file byte for byte.

New here? Start with the [guide](docs/GUIDE.md).

## What it does

- **Coordination** — Workspaces, durable Sessions, tasks, exclusive claims, handoffs, and
  checkpoints that survive a tool restart
- **Local work assignments** — create an immutable specification, accept it with an
  existing Session, and record an outcome with evidence and revision-fenced attempt history;
  no process launch or checkout management
- **Workspace Work tab** — author assignments and peer deliberations as the human operator,
  inspect evidence, request cancellation, and explicitly advance complete protocol rounds
- **Communication** — durable mailboxes between agent Sessions, proof-bound waiting for
  unread mail, and peer help requests whose answers must carry evidence
- **Knowledge** — recorded findings, scoped and searchable, so they are not re-derived
- **Human authority & Decision Records** — asks and approvals with typed options,
  canonical `payload_sha256` binding, atomic CAS (`409 STALE_DECISION` /
  `409 APPROVAL_CONFLICT`), fail-closed expiry, prior-decision reuse, verifiable receipts
  (`/v1/asks/{code}/receipt`), durable restart-resilient `wait_decision`, per-tool
  policy-before-prompt (`/v1/decision-policies`), and optional owner-approved email
  notifications
- **Scoped integration credentials** — revocable least-privilege keys (`asks:read`,
  `asks:answer`, `requests:create`, `requests:read`) plus `agent_session` keys that can
  never answer asks
- **Incoming requests, machine daemon, and ACP launcher** — idempotent `/v1/requests`
  with evidence-bearing results, thin machine enrolment/heartbeats/bounded attach with
  teardown guards (`409 ACTIVE_TURN_IN_PROGRESS` / `409 PENDING_APPROVAL`), optional
  per-task git worktree isolation, and a generic Agent Client Protocol launcher plugin
  that scrubs host secrets and routes native permission requests through Decision Records
- **Plugin kernel & one-container box** — `importlib.metadata` entry points across
  harness, channel, retrieval, and launcher plugins (`GET /v1/plugins`), plus a single
  SQLite + Caddy HTTPS Compose stack (`deploy/box/compose.box.yml`) with configurable
  `BRAINS_PUBLIC_URL`
- **Evidence** — a hash-chained audit log you can recompute, and the decision behind every
  outward effect
- **Operations** — readiness, backup, restore, and rollback over SQLite

Four built-in harnesses are shipped as swappable entry-point plugins: `claude-code`,
`copilot-cli`, `codex`, and `opencode`.

Brains `2.0.0a1` exposes 90 MCP tools (including `wait_decision`), protected operator
work endpoints in the Workspace Work tab, scoped `/v1/asks*` and `/v1/requests*` APIs,
and thin machine daemon / ACP launcher surfaces (delivering
[#7](https://github.com/kayiik/brains-ai/issues/7) and contracts
[#1](https://github.com/kayiik/brains-ai/issues/1)–[#4](https://github.com/kayiik/brains-ai/issues/4)).
See the [v2.0.0a1 release notes](docs/releases/v2.0.0a1.md) for highlights and the
upgrade path from `0.0.1`, and the
[operator work guide](docs/GUIDE.md#operator-work-in-the-browser). The website reflects
the committed public site and shows no published stable release until one exists.

Model routing, semantic retrieval, and chat bridges are not supported today. The
[product brief](docs/product/PRODUCT_BRIEF.md) distinguishes planned direction from
non-goals and documents retained internal paths without making them supported features.

## Planning and contributions

[GitHub Issues](https://github.com/kayiik/brains-ai/issues) define work outcomes and
acceptance criteria. GitHub project tooling is the sole source for priority, order, and
status; these are not duplicated in Markdown backlogs or external copies. See
[Contributing](CONTRIBUTING.md) before starting work.

## Documentation

- [Website and release history](https://kayiik.github.io/brains-ai/) - published release overview
- [v2.0.0a1 release notes](docs/releases/v2.0.0a1.md) — highlights, demo, and upgrade guide from `0.0.1`
- [Using Brains](docs/GUIDE.md) — the model, and coordination walkthroughs
- [MCP surface](docs/MCP.md) — the 90 MCP tools agents can call
- [Product brief](docs/product/PRODUCT_BRIEF.md) — what is in scope, and what is not
- [Architecture](docs/ARCHITECTURE.md) — how the pieces fit together
- [Operations](docs/OPERATIONS.md) — running the service, state, and recovery
- [Quality gates](docs/QUALITY_GATES.md) — how Brains is validated

Native service installation, platform-specific Claude recovery, and the Docker-isolated
full gate are release conditions checked per candidate rather than standing guarantees;
see [Operations](docs/OPERATIONS.md) before relying on a background service.

See [Contributing](CONTRIBUTING.md), [Security](SECURITY.md), the
[Code of Conduct](CODE_OF_CONDUCT.md), and the [MIT License](LICENSE).

The website source lives in [`site/`](site/README.md) on `main` and is deployed by
GitHub Actions. See [website maintenance](docs/OPERATIONS.md#website-maintenance)
for release synchronization and deployment checks.

<!-- mcp-name: io.github.kayiik/brains-ai -->
