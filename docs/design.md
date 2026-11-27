# Scheduling design

The workflow, the controller, and GitHub Actions own different decisions.
A workflow declares a resource profile and architecture in `runs-on`. The
controller decides whether more capacity is needed and on which host to start
it. GitHub assigns each job to an online runner whose labels match.

```yaml
runs-on: [self-hosted, linux, x64, pool-4g]
```

Job-to-runner matching happens in GitHub. The triggering job ID is an
accounting reference in the controller. Another eligible job with the same
labels can receive the resulting capacity.
[GitHub self-hosted runner routing](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners)

## Admission and placement

A repository-scoped controller periodically reads the GitHub job and runner
state. It considers queued, unassigned jobs from configured branches and
allowlisted `push`, `workflow_dispatch` or `schedule` runs from the target
repository. Before starting new capacity, it matches queued demand to
compatible idle runners and pending leases, consuming each available slot at
most once per reconciliation.

For each uncovered job, it looks up the resource profile by label. The profile
contains an ordered list of candidate hosts. The first eligible host passing
all the following checks gets the new runner.

| Gate | Input |
| --- | --- |
| Routing | The required job labels must be present on the proposed runner. The host must be healthy and accepting new leases. |
| Reserved memory | Existing leases and the proposed profile must fit within the host's configured runner memory budget. |
| Measured memory | Linux `MemAvailable` must cover the host floor, the new profile, and the unused portion of existing reservations. Active runner memory comes from cgroup v2. |
| Disk | Free filesystem space must cover configured workspace reservations and leave the host floor. |
| Pressure | Linux PSI reports CPU `some`, memory `full` and I/O `some` over the most recent ten seconds. Exceeding a configured limit skips the host in that reconciliation. |
| Runner count | The per-host count limit, when configured, also applies. |

For example, the sample 4 GiB profile prefers host B. If B is low on disk
space or cannot reserve another 4 GiB, the same job can create capacity
on host A. When both fail admission, GitHub retains the job in its queue.
Candidates keep their configured order even if a later host has lower load.

A fresh lease consumes capacity immediately in its current reconciliation.
Running a second controller against the same hosts with separate state
would defeat this reservation. All workers represented by one host entry
must share the resource metrics that the admission policy uses. Shared
physical hosts, virtualization and independent Docker resource limits require
additional accounting.

## Reuse the placement API

Install the published release into the operator's environment to use
`runner_pool.placement` in a separate controller. Pin the release version
and verify its archive digest before installation.

- `place_job(required, idle_slots, choices, check_capacity)` consumes one
  matching idle slot or finds the first admissible host in the supplied order.
  The result contains the selected idle runner or host and a mapping of the
  hosts checked and blocked. Pass candidates whose labels satisfy the job.
  The callback returns an operator-defined failure reason or `None`. Keep
  queue priority, lease persistence and job launch in the calling controller.
- `resources_blocked(...)` compares deployment-normalized resource data
  in this order: reserved runner memory, available memory, required PSI,
  then disk. Values exactly at their limit pass. Missing or invalid
  required PSI blocks admission. Calculate shared host reservations and
  external resource budgets before calling it.

## Worker protocol and lifecycle

Each host entry provides an argument vector. A local command or SSH forced
command receives a JSON request on stdin and writes a JSON reply to stdout.
The controller derives the GitHub runner name from its deployment prefix
and a 24-character hexadecimal lease ID. The host uses the same ID for its
systemd unit and lease directory.

| Request fields | Response and effect |
| --- | --- |
| `op = "status"` | Available memory, filesystem headroom, PSI, and a lease map with `active` or `finished` values. The bundled worker also returns configured profile memory and measured cgroup memory per active lease. |
| `op = "start"`, `tag`, `profile`, `jit` | Starts the transient service and returns an empty JSON object on success. |
| `op = "finish"`, `tag` | Cleans a finished lease and returns an empty JSON object. An active service prevents cleanup. |
| `op = "retire"`, `tag` | Retires a drained listener and returns an empty JSON object. Running job processes prevent retirement. |

The controller skips a host if its worker request fails or it sees an unknown
host lease. The bundled worker reports its actual memory limits so profile
drift blocks new admissions for the affected profile.

The controller records a lease before requesting a repository-scoped JIT
configuration. It passes the configuration to the selected agent over stdin.
The worker prepares a lease workspace, starts a transient systemd unit with
the profile's cgroup limits, and lets the GitHub runner execute one job.
After execution, reconciliation removes the workspace and stale registration.
Unused leases are eligible for retirement after a configured grace period.

State and the GitHub API can disagree after a timeout. Keep the state
directory for restart and recovery. Reconciliation uses the known lease,
worker status and the corresponding registration to choose cleanup.
A GitHub registration can appear idle while a job is being assigned. The
controller removes the dispatch label and waits for a two-minute grace period.
The worker checks for an executing job before reclaiming an active lease.
The controller removes the stale registration once worker cleanup succeeds.

Source code is stdlib Python. See [deployment](deployment.md) for the concrete
systemd and SSH setup.
