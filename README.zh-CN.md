# GitHub Runner Pool

[English](README.md) | 简体中文

[![CI](https://github.com/BANG404/github-runner-pool/actions/workflows/ci.yml/badge.svg)](https://github.com/BANG404/github-runner-pool/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

在多台 Linux 物理机上按需启动 GitHub Actions 的一次性 Runner。使用 TOML 配置资源档位和主机优先级。当前可用容量不足时，控制器检查候选主机的内存、磁盘和系统压力，再启动满足条件的 Runner。

```text
GitHub Actions Job 标签
  → 控制器检查队列、租约和主机预算
  → Linux worker 通过 systemd 启动一次性 JIT Runner
  → GitHub 把 Job 派给标签匹配的 Runner
```

[部署文档](docs/deployment.md) · [调度设计](docs/design.md) ·
[发行版本](https://github.com/BANG404/github-runner-pool/releases) · [发布验证](docs/releasing.md)

## 快速开始

控制器和 worker 使用 Python 3.11 或更高版本。Worker 主机需要运行 systemd 的 Linux、cgroup v2、PSI，以及解包后的对应架构 GitHub Actions Runner。

```sh
git clone https://github.com/BANG404/github-runner-pool.git
cd github-runner-pool
python3 -m runner_pool validate examples/pool.toml
python3 -m unittest discover -s tests -v
```

部署时，按私有 GitHub 仓库和自管主机修改 [pool.toml](examples/pool.toml) 和
[worker.toml](examples/worker.toml)。将 [example.yml](examples/example.yml) 放到目标私有仓库的
`.github/workflows/example.yml`。在控制器上设置 `GITHUB_TOKEN_FILE` 或
`GITHUB_TOKEN`。先查看单轮调度计划，再开启自动创建 Runner。

```sh
python3 -m runner_pool run /etc/runner-pool/pool.toml --once
python3 -m runner_pool run /etc/runner-pool/pool.toml --apply
```

默认只预演。新增机器时，在 TOML 里新增 `[hosts.<name>]`，再把它加入对应资源档位的主机顺序。每份物理资源预算只对应一个主机条目。当前版本支持通过本地命令或 SSH 管理原生 Linux Worker，检查 Runner 进程的资源、磁盘和 Linux PSI。虚拟机父机共享预算、Windows／WSL 适配器及 Docker 守护进程独立计量属于后续扩展。

## 信任边界

目标仓库必须是私有仓库，Workflow 写入者应属于同一个信任域。分支和 Workflow 白名单控制何时创建 Runner。GitHub 按标签派单，因此同仓库的其他匹配 Job 也可以接单。多个使用同一 Unix 账号的 Runner 共享该账号的信任域。不同信任域请使用不同的 Runner 池和执行环境。 [安全说明](SECURITY.md)

文档结构和可验证发布工作流参考 [TerminalHook](https://github.com/BANG404/Codex_Terminalhook)。
