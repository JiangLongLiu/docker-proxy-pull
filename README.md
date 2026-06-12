# Docker Proxy Pull

🔧 Qoder skill for pulling Docker images through HTTP proxy on remote Linux hosts. Supports ghcr.io, Docker Hub, quay.io, and more.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[[English](README.md)] [[中文](README_zh.md)]

## Overview

Docker Proxy Pull automates the process of pulling container images from external registries on hosts that cannot directly access the internet. It features a layered proxy diagnostic system, automatic slow-pull detection with upgrade to systemd-level proxy, SFTP-based configuration management, and comprehensive post-deployment cleanup.

This skill is designed for homelab and enterprise environments where remote Linux hosts sit behind restricted network boundaries. It handles the common pitfall that shell-level `HTTP_PROXY` environment variables do not propagate to the Docker daemon (which runs as a systemd service), automatically detecting slow pulls and upgrading to daemon-level proxy configuration.

## Features

- 🔍 **Layered Proxy Diagnosis**: 5-level diagnostic (ping → port → HTTP → HTTPS → Docker daemon) with decision tree
- 🚀 **Smart Slow-Pull Detection**: Real-time progress monitoring via SSH channel, auto-upgrade to systemd proxy when pull exceeds 300s threshold
- 🔒 **SFTP Configuration**: Uses paramiko SFTP for reliable file writes (avoids heredoc EOF issues in paramiko exec_command)
- 🧹 **Three-Layer Auto Cleanup**: Automatically removes proxy configs from systemd drop-in, daemon.json, and shell environment after successful pull
- 📋 **Multiple Strategies**: Temporary env vars → systemd proxy → registry mirror → offline transfer
- ⚡ **Remote Password CSV**: Automatic credential loading from password.csv for unattended operation

## Quick Start

### Prerequisites

- Python 3.10+ with `paramiko` installed
- Remote host with Docker and docker compose
- Known proxy address and port

### Usage

```bash
# Basic usage (auto-cleanup after successful pull)
python scripts/proxy_pull.py \
  --host 192.168.1.100 \
  --user root \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/goauthentik/server:2026.5.3

# Keep proxy config (for batch pulling multiple images)
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image2:tag \
  --no-cleanup

# Cleanup only (remove residual proxy configs without pulling)
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --cleanup-only
```

## Examples

### Example 1: Pull authentik server image with auto-diagnosis

```bash
python scripts/proxy_pull.py \
  --host 192.168.123.54 \
  --user root \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/goauthentik/server:2026.5.3
```

**Output:**
```
[Diagnosis] Proxy 192.168.123.222:7890 reachable
[Diagnosis] Port 7890 open
[Diagnosis] HTTP proxy OK
[Diagnosis] HTTPS CONNECT OK
[Strategy 1] Starting temp-env pull...
[Strategy 1] Layer 1/27 downloading... (elapsed: 45s)
[Strategy 1] Slow pull detected (300s threshold exceeded), upgrading...
[Strategy 2] Writing systemd drop-in via SFTP...
[Strategy 2] Docker daemon restarted with proxy
[Strategy 2] Pull completed successfully
[Cleanup] Removing systemd drop-in configs...
[Cleanup] Docker daemon restarted without proxy
[Done] All proxy configurations cleaned up
```

### Example 2: Cleanup only after manual pull

```bash
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --cleanup-only
```

**Output:**
```
[Cleanup] Scanning systemd drop-in directory...
[Cleanup] Removed: /etc/systemd/system/docker.service.d/http-proxy.conf
[Cleanup] Checking daemon.json for proxies field...
[Cleanup] No proxies in daemon.json
[Cleanup] Checking shell environment...
[Cleanup] Docker daemon restarted
[Cleanup] Verified: no proxy configurations remain
```

## Workflow

### Script Execution Flow

1. **Diagnose** → 5-layer proxy detection (ping / port / HTTP / HTTPS / Docker daemon)
2. **Strategy 1** → Temporary env var pull with real-time channel monitoring
3. **Slow Detection** → Exceeds `--slow-threshold` seconds (default 300) with no progress → auto-interrupt
4. **Strategy 2** → SFTP write systemd drop-in → restart Docker daemon → pull → auto-cleanup
5. **Cleanup (default)** → Remove systemd drop-in + daemon.json proxies + shell env vars → restart Docker

### Key Mechanism

Shell-level `HTTP_PROXY` only affects the current shell process — it does **not** propagate to the Docker daemon (which runs as a systemd service). This is why `HTTP_PROXY=... docker pull` sometimes works for `docker` CLI commands but the daemon itself times out. The skill automatically detects this and upgrades to systemd-level proxy configuration.

## Files

```
docker-proxy-pull/
├── SKILL.md              # Main skill documentation
├── README.md             # English documentation (This file)
├── README_zh.md          # Chinese documentation
├── LICENSE               # MIT License
└── scripts/
    └── proxy_pull.py     # Main automation script
```

## Best Practices

### Before Pulling

1. ✅ Verify proxy connectivity with `curl -sf -x http://proxy:port https://ghcr.io/v2/`
2. ✅ Ensure password.csv contains correct credentials (UTF-8 encoded)
3. ✅ Check disk space on remote host before large image pulls

### After Pulling

1. ✅ Verify proxy cleanup with `docker info | grep -i proxy`
2. ✅ Confirm container starts correctly with `docker compose up -d`
3. ✅ Check container health with `docker compose ps`

## Troubleshooting

### Common Issues

**Issue: "context deadline exceeded" during docker pull**
**Solution:** This means the Docker daemon has no proxy configured. The skill auto-detects this and upgrades to systemd proxy (Strategy 2).

**Issue: Pull speed drops to near-zero after initial fast download**
**Solution:** Normal for some proxies. The skill monitors layer progress and auto-upgrades when the 300s threshold is exceeded. Adjust with `--slow-threshold`.

**Issue: heredoc EOF marker appears in config files**
**Solution:** Use SFTP-based file writing instead of heredoc in paramiko. The skill uses SFTP by default.

**Issue: Proxy still active after cleanup**
**Solution:** Run with `--cleanup-only` to clean all three layers: systemd drop-in, daemon.json, and shell environment.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Feedback

> Issues are intentionally disabled on this repository (see publish workflow Step 9).
> For bug reports or feature requests:
>
> - 📧 Reach out via the maintainer's GitHub profile
> - 🍴 Fork the repo and send a Pull Request

## ⭐ Show Your Support

If this skill helped you, please give it a star!

---

Made with ❤️ by [JiangLongLiu](https://github.com/JiangLongLiu)
