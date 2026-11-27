# Security

This project provisions self-hosted runners for a private, repository-scoped
pool. Use a private repository restricted to trusted workflow authors.
Workflow and branch admission rules determine when the controller creates
capacity. All matching jobs that GitHub allows onto the same runner group can
use that capacity. The controller cannot grant an exclusive claim on a runner
to the particular job that caused scale-up.

Keep the controller's GitHub token, worker credentials and deployment config
out of workflow checkouts. Pin and verify SSH host keys. Limit the worker SSH
key and sudo role to the documented worker command. Use an administrator-owned
worker checkout, runner distribution, and configuration. The account that
executes jobs should have no sudo or Docker-group membership. Run different
trust domains on separate machines or isolated environments.

A job can access other files and processes owned by its Unix user. systemd
limits resources and contains job processes for cleanup. Strong workload
isolation requires a separate execution environment. Give each host a dedicated
worker account and include worker journals only in operator-controlled logs.

Report suspected vulnerabilities privately through the maintainer's
[GitHub Security page](https://github.com/BANG404/github-runner-pool/security).
For an active compromise, revoke affected credentials and preserve relevant
controller and worker logs before re-enabling provisioning.
