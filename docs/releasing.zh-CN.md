# 开发和发布

[English](releasing.md) | 简体中文

项目在 GitHub 托管 Runner 上运行测试矩阵并验证源码包。日常开发针对
`main`，发布使用版本标签。发布前先将 `pyproject.toml` 的版本更新合入
`main`，并运行本地校验。

```sh
python3 -m unittest discover -s tests -v
python3 -m runner_pool validate examples/pool.toml
python3 -m runner_pool --help
```

从 `main` 手动运行 **Release** 工作流，传入版本标签和完整提交 SHA。
以下以 `0.1.0` 为例。

```sh
repo=BANG404/github-runner-pool
sha=$(gh api "repos/$repo/branches/main" --jq .commit.sha)
gh workflow run release.yml --repo "$repo" --ref main \
  -f tag=v0.1.0 -f "source_revision=$sha"
```

工作流验证指定的源代码和包版本，并复用 CI 的验证步骤。只有发布 Job
拥有 GitHub Release 写权限。已有标签必须指向同一源提交。

发行资产包含源码包 `github-runner-pool-v0.1.0.tar.gz`、`SHA256SUMS.txt` 和
`build-info.json`。解包前核对元数据中的源提交和文件校验值。

```sh
sha256sum --check SHA256SUMS.txt
```

项目结构和精确源提交验证参考
[TerminalHook 的发布设计](https://github.com/BANG404/Codex_Terminalhook/blob/main/docs/releasing.zh-CN.md)。
