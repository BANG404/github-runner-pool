# Deploy a pool

Use a private GitHub repository with trusted workflow writers. The example
has a controller that can start workers on its own Linux host and a second
host over SSH. Use separate resources and identities for separate trust domains.

## Prepare each Linux worker host

Use Python 3.11 or later, systemd, cgroup v2 and Linux PSI. Download the official
GitHub Actions runner for each host's architecture, verify the checksum, and
extract it at `/opt/actions-runner`. Install the runner's OS dependencies where
required. Keep the distribution unconfigured and
owned by root. The worker copies it into an independent lease directory for each
runner. Use a current upstream distribution so that fresh leases start with a
supported runner version. Keep a root-owned release checkout at `/opt/github-runner-pool`.
Use canonical absolute paths. The worker configuration, runner distribution,
and worker-state path and their parent directories must be root-owned and
protected from group or public writes. The state path's parent must already
exist. The worker creates the final directory with mode `0711` for job-user
traversal into its own workspace.
[GitHub runner downloads](https://github.com/actions/runner/releases)

Create the dedicated, unprivileged job user `gha-runner` on each worker.
The account executes workflow code. Use a separate account for an incoming
SSH connection. With the release checkout present, install the examples as
root.

```sh
cd /opt/github-runner-pool
sudo install -d -m 0755 /etc/runner-pool
sudo install -m 0600 examples/worker.toml /etc/runner-pool/worker.toml
sudo install -m 0755 examples/runner-pool-worker /usr/local/sbin/runner-pool-worker
sudo install -m 0644 examples/runner-pool.slice /etc/systemd/system/runner-pool.slice
sudo systemctl daemon-reload
```

Edit `worker.toml` as root. Use the same profile names and memory limits on
the controller and every worker that advertises those profiles. Set the
host-level slice cap for that physical machine and keep the controller's
`memory_budget_mib` within it. The sample slice is for host A. For the sample
host B, set `MemoryMax=12G`. The worker uses systemd for one transient service
per lease, with a separate work directory, tool cache and home directory.
Its logs go to the system journal. The configured disk budget reserves
capacity for admission. Use filesystem quotas separately if workloads need
enforced per-job disk ceilings.

For the local example, give `runner-pool-controller` this exact command in
a sudoers drop-in edited with `visudo`.

```sudoers
runner-pool-controller ALL=(root) NOPASSWD: /usr/local/sbin/runner-pool-worker ""
```

For each remote host, use a dedicated SSH account named `runner-pool` and
grant that account the same exact sudo command. Provision the controller's
public key with the following `authorized_keys` options. Replace the sample key
placeholder with the actual public key. Disable alternate authentication for
this account. Pin the worker's host key in the controller account's
`known_hosts` after verifying its fingerprint independently.

```text
restrict,command="/usr/bin/sudo -n /usr/local/sbin/runner-pool-worker" ssh-ed25519 <controller-public-key>
```

Check status through the same account and transport that the controller
will use. The agent accepts one JSON request on stdin and returns one JSON
response on stdout. No runner credential is needed for the status request.

```sh
printf '%s\n' '{"op":"status"}' |   ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -- runner-pool@host-b.example.test
```

## Set up the controller

Create a dedicated local service account named `runner-pool-controller`,
with a home directory for its SSH configuration. Install the project under
`/opt/github-runner-pool` and copy
[pool.toml](../examples/pool.toml) to `/etc/runner-pool/pool.toml`. Make the
controller configuration readable by the controller account and writable
only by administrators. Use one state directory and one distinct runner name
prefix for this deployment.

Create a token scoped to the target repository with repository **Actions:
Read** and **Administration: Read and write** permissions. Place it in a
permissions-restricted file. The sample service loads the token from the
root-owned `/etc/runner-pool/github-token` file using systemd credentials.
For a manual invocation, use `GITHUB_TOKEN_FILE` with an account-readable
file. The controller holds the repository API token. Each worker receives
only the JIT configuration for its lease.
[Workflow jobs REST API](https://docs.github.com/en/rest/actions/workflow-jobs) ·
[Self-hosted runners REST API](https://docs.github.com/en/rest/actions/self-hosted-runners)

Review the target repository, branch allowlist and workflow allowlist
in `pool.toml`. Validate the config and perform a read-only run from the
checkout as the controller account. For manual operation, create the state
directory with owner `runner-pool-controller` and mode `0700` first.

```sh
python3 -m runner_pool validate /etc/runner-pool/pool.toml
GITHUB_TOKEN_FILE=/path/to/controller-readable-token   python3 -m runner_pool run /etc/runner-pool/pool.toml --once
```

Copy [example.yml](../examples/example.yml) to
`.github/workflows/example.yml` on the allowed branch in the target repository.
Dispatch it manually and run a dry reconciliation to inspect placement.
Start the sample service once you have verified the plan and trust settings.

```sh
cd /opt/github-runner-pool
sudo install -m 0644 examples/runner-pool-controller.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now runner-pool-controller.service
sudo journalctl -u runner-pool-controller.service
```

Check the resulting GitHub Actions job's labels and runner name. After the
job finishes, confirm its transient unit and lease workspace are reclaimed
on the worker host. The open-source project uses GitHub-hosted runners for its
own CI. The example smoke workflow exercises a real pool in your private
target repository.

## Add or retire a physical machine

1. Install the worker on the new host, and test its status through its pinned
   SSH identity. Match the local runner distribution to its architecture.
2. Add a `[hosts.<name>]` block with its exec command, architecture label,
   reserved memory ceiling, minimum free memory and minimum filesystem
   headroom. For ARM64, set `labels = ["arm64"]` and use `arm64` in the
   corresponding job's `runs-on` requirements.
3. Insert the host into each applicable profile's ordered host list, validate
   the configuration and restart the controller to load it.
4. To take a host out of service, apply `drain = true` and reload the
   controller. Leave the host and its transport configured until its current
   work and leases are reconciled. Then remove the host from its profile lists
   and from the host table.

Each host entry represents an independent capacity domain. Run one controller
per pool. When multiple guests share a physical machine or filesystem, use
conservative budgets that allocate a fixed share to each guest. The baseline
controller has no shared-parent budget.
