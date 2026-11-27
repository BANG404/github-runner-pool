# GitHub Runner Pool

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/BANG404/github-runner-pool/actions/workflows/ci.yml/badge.svg)](https://github.com/BANG404/github-runner-pool/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Run repository-scoped, just-in-time GitHub Actions runners across multiple
physical Linux machines. Define resource profiles and host order in TOML.
The controller starts an ephemeral runner when queued demand cannot be served by
existing capacity and a candidate host passes memory, disk and pressure checks.

```text
GitHub Actions job labels
  -> controller checks queue, leases and host budgets
  -> Linux worker starts one systemd-managed JIT runner
  -> GitHub assigns a matching job
```

[Deployment](docs/deployment.md) · [Scheduling design](docs/design.md) ·
[Releases](https://github.com/BANG404/github-runner-pool/releases) · [Release verification](docs/releasing.md)

## Quick start

Use Python 3.11 or later. Worker machines need Linux with systemd, cgroup v2,
PSI and an extracted GitHub Actions runner distribution for their architecture.

```sh
git clone https://github.com/BANG404/github-runner-pool.git
cd github-runner-pool
python3 -m runner_pool validate examples/pool.toml
python3 -m unittest discover -s tests -v
```

To deploy, adapt [pool.toml](examples/pool.toml) and
[worker.toml](examples/worker.toml) to a private repository and operator-controlled
worker hosts. Copy [example.yml](examples/example.yml) to
`.github/workflows/example.yml` in the target repository. Set `GITHUB_TOKEN_FILE`
or `GITHUB_TOKEN` on the controller, then inspect one reconciliation before
enabling provisioning.

```sh
python3 -m runner_pool run /etc/runner-pool/pool.toml --once
python3 -m runner_pool run /etc/runner-pool/pool.toml --apply
```

Dry-run is the default. Add a worker by creating a `[hosts.<name>]` block and
adding its name to the ordered host lists of the profiles it can run. Give each
physical resource domain one host entry. This release supports native Linux
workers over a local command or SSH. Its resource checks cover runner processes,
disk and Linux PSI. Shared hypervisor budgets, Windows/WSL adapters and
independent Docker daemon accounting are outside this baseline.

## Trust model

Deploy against a private repository with trusted workflow writers. The
workflow and branch allowlists control provisioning. GitHub routes jobs by
runner labels, and other eligible jobs in the target repository can claim a
matching runner. Concurrent runners sharing a Unix account also share a trust
boundary. Use different pools and execution environments for different trust
domains. [Security policy](SECURITY.md)

The documentation layout and verified release workflow draw on
[TerminalHook](https://github.com/BANG404/Codex_Terminalhook).
