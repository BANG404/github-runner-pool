# Development and releases

English | [简体中文](releasing.zh-CN.md)

GitHub-hosted CI runs the Python test matrix and verifies the source archive.
Development uses `main` and versioned releases. Review and land a version
change in `pyproject.toml` before publishing. Run the same local checks used
by CI.

```sh
python3 -m unittest discover -s tests -v
python3 -m runner_pool validate examples/pool.toml
python3 -m runner_pool --help
```

To publish a version, use the **Release** workflow on `main` with the
intentional version and full source SHA. For example, for version `0.1.0`:

```sh
repo=BANG404/github-runner-pool
sha=$(gh api "repos/$repo/branches/main" --jq .commit.sha)
gh workflow run release.yml --repo "$repo" --ref main \
  -f tag=v0.1.0 -f "source_revision=$sha"
```

The workflow verifies the exact source and package version, reuses the
CI verification steps and grants GitHub release write permissions only to
the publication job. A preexisting tag must resolve to the same source.

A release contains the source archive `github-runner-pool-v0.1.0.tar.gz`,
`SHA256SUMS.txt`, and `build-info.json`. Compare the source revision in build
metadata against the intended tag and verify the downloaded assets before
unpacking.

```sh
sha256sum --check SHA256SUMS.txt
```

The layout and exact-revision verification follow the
[TerminalHook release design](https://github.com/BANG404/Codex_Terminalhook/blob/main/docs/releasing.md).
