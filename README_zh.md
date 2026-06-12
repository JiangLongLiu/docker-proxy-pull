# Docker 代理镜像拉取

🔧 Qoder skill：通过 HTTP 代理在远程 Linux 主机上拉取外网 Docker 镜像（ghcr.io / Docker Hub / quay.io 等）

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[[English](README.md)] [[中文](README_zh.md)]

## 概述

Docker Proxy Pull 自动化处理在无法直连外网的远程主机上拉取容器镜像的流程。具备分层代理诊断系统、自动慢速拉取检测与 systemd 级代理升级、基于 SFTP 的配置管理、以及全面的部署后清理功能。

本 skill 面向家庭实验室和企业环境，处理远程 Linux 主机处于受限网络边界的场景。它解决了常见的陷阱：shell 级别的 `HTTP_PROXY` 环境变量不会传递给 Docker daemon（作为 systemd 服务运行），自动检测慢速拉取并升级到 daemon 级代理配置。

## 功能特性

- 🔍 **分层代理诊断**：5 层诊断（ping → 端口 → HTTP → HTTPS → Docker daemon）配合决策树
- 🚀 **智能慢速拉取检测**：通过 SSH channel 实时监控进度，拉取超过 300 秒阈值时自动升级到 systemd 代理
- 🔒 **SFTP 配置写入**：使用 paramiko SFTP 可靠写入文件（避免 paramiko exec_command 中的 heredoc EOF 问题）
- 🧹 **三层自动清理**：拉取成功后自动删除 systemd drop-in、daemon.json 和 shell 环境中的代理配置
- 📋 **多种策略**：临时环境变量 → systemd 代理 → Registry 镜像加速 → 离线传输
- ⚡ **远程密码 CSV**：从 password.csv 自动加载凭据，支持无人值守操作

## 快速开始

### 前置条件

- Python 3.10+，安装 `paramiko`
- 远程主机已安装 Docker 和 docker compose
- 已知代理地址和端口

### 使用方法

```bash
# 基本用法（拉取成功后自动清理所有代理配置）
python scripts/proxy_pull.py \
  --host 192.168.1.100 \
  --user root \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/goauthentik/server:2026.5.3

# 保留代理配置（适合批量拉取多个镜像）
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image2:tag \
  --no-cleanup

# 仅清理残留代理（不拉取）
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --cleanup-only
```

## 使用示例

### 示例 1：拉取 authentik server 镜像（自动诊断 + 慢速升级）

```bash
python scripts/proxy_pull.py \
  --host 192.168.123.54 \
  --user root \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/goauthentik/server:2026.5.3
```

**输出：**
```
[诊断] 代理 192.168.123.222:7890 可达
[诊断] 端口 7890 开放
[诊断] HTTP 代理正常
[诊断] HTTPS CONNECT 正常
[策略 1] 启动临时环境变量拉取...
[策略 1] 第 1/27 层下载中... (耗时: 45s)
[策略 1] 检测到慢速拉取（超过 300 秒阈值），升级中...
[策略 2] 通过 SFTP 写入 systemd drop-in 配置...
[策略 2] Docker daemon 已使用代理重启
[策略 2] 拉取成功完成
[清理] 删除 systemd drop-in 配置...
[清理] Docker daemon 已重启，代理已移除
[完成] 所有代理配置已清理
```

### 示例 2：仅清理残留代理配置

```bash
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --cleanup-only
```

**输出：**
```
[清理] 扫描 systemd drop-in 目录...
[清理] 已删除: /etc/systemd/system/docker.service.d/http-proxy.conf
[清理] 检查 daemon.json 中的 proxies 字段...
[清理] daemon.json 无 proxies 字段
[清理] 检查 shell 环境变量...
[清理] Docker daemon 已重启
[清理] 验证通过：无代理配置残留
```

## 工作流

### 脚本执行流程

1. **诊断** → 5 层代理检测（ping / 端口 / HTTP / HTTPS / Docker daemon）
2. **策略 1** → 临时环境变量拉取，实时 channel 监控
3. **慢速检测** → 超过 `--slow-threshold` 秒（默认 300）且无进度 → 自动中断
4. **策略 2** → SFTP 写入 systemd drop-in → 重启 Docker daemon → 拉取 → 自动清理
5. **清理（默认）** → 删除 systemd drop-in + daemon.json proxies + shell 环境变量 → 重启 Docker

### 关键机制

Shell 级别的 `HTTP_PROXY` 仅影响当前 shell 进程，**不会传递给 Docker daemon**（作为 systemd 服务运行）。这就是为什么 `HTTP_PROXY=... docker pull` 有时 CLI 命令可以工作，但 daemon 本身超时的原因。本 skill 自动检测此情况并升级到 systemd 级代理配置。

## 文件结构

```
docker-proxy-pull/
├── SKILL.md              # 主要 skill 文档
├── README.md             # 英文文档
├── README_zh.md          # 中文文档（本文件）
├── LICENSE               # MIT 许可证
└── scripts/
    └── proxy_pull.py     # 主自动化脚本
```

## 最佳实践

### 拉取前

1. ✅ 使用 `curl -sf -x http://代理:端口 https://ghcr.io/v2/` 验证代理连通性
2. ✅ 确保 password.csv 包含正确的凭据（UTF-8 编码）
3. ✅ 大镜像拉取前检查远程主机磁盘空间

### 拉取后

1. ✅ 使用 `docker info | grep -i proxy` 验证代理已清除
2. ✅ 使用 `docker compose up -d` 确认容器正常启动
3. ✅ 使用 `docker compose ps` 检查容器健康状态

## 故障排除

### 常见问题

**问题：docker pull 时出现 "context deadline exceeded"**
**解决方案：** 表示 Docker daemon 未配置代理。本 skill 会自动检测此情况并升级到 systemd 代理（策略 2）。

**问题：初始下载速度快，之后降速接近零**
**解决方案：** 某些代理的正常行为。本 skill 监控层进度并在超过 300 秒阈值时自动升级。可通过 `--slow-threshold` 调整阈值。

**问题：配置文件中出现 heredoc EOF 标记**
**解决方案：** 使用 SFTP 写入替代 paramiko 中的 heredoc。本 skill 默认使用 SFTP。

**问题：清理后代理仍然生效**
**解决方案：** 使用 `--cleanup-only` 运行，清除所有三层：systemd drop-in、daemon.json 和 shell 环境变量。

## 许可证

本项目采用 MIT 许可证 - 查看 [LICENSE](LICENSE) 文件了解详情。

## 反馈

> 本仓库**未启用 Issues**（见发布流程步骤 9）。如需反馈：
>
> - 📧 通过维护者的 GitHub 主页联系
> - 🍴 Fork 仓库后提交 Pull Request

## ⭐ 支持我们

如果这个 skill 对您有帮助，请给它一个星标！

---

由 [JiangLongLiu](https://github.com/JiangLongLiu) 用 ❤️ 制作

