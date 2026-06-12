---
name: docker-proxy-pull
description: 通过 HTTP 代理在远程 Linux 主机上拉取外网 Docker 镜像（ghcr.io / Docker Hub / quay.io 等）。包含代理诊断、临时环境变量拉取、永久代理配置与部署后清理。当用户提及"远程拉取镜像"、"Docker 代理"、"镜像拉取超时"、"ghcr.io 不通"、"配置代理拉镜像"、"离线导入镜像"时使用。
---

# Docker 代理镜像拉取

在无法直连外网 registry 的远程主机上，通过 HTTP 代理拉取 Docker 镜像。

**核心原则：临时优先，用完即清。** 优先使用临时环境变量拉取镜像，仅在必要时才配置永久代理，且部署完成后必须清除。

**关键机制：** `HTTP_PROXY` shell 环境变量仅影响当前 shell 进程，**不会传递给 Docker daemon**。Docker daemon 作为 systemd 服务运行，只有通过 systemd drop-in 配置的代理才能被 daemon 识别。这是策略 1 偶尔失败的根本原因。

## 前置条件

- 远程主机已安装 Docker + docker compose
- 已知代理地址和端口（如 `192.168.123.222:7890`）
- 需要 paramiko + scp（Python）用于无人值守操作

## 第一步：分层代理诊断

在远程主机上按顺序执行，避免盲目配置：

```bash
# 1. 网络层：代理主机是否可达
ping -c 2 -W 3 <代理IP>

# 2. 端口层：代理端口是否开放
nc -zv -w 5 <代理IP> <代理端口>

# 3. HTTP 协议：代理能否转发 HTTP 请求
curl -sf --max-time 10 -x http://<代理IP>:<代理端口> http://httpbin.org/ip

# 4. HTTPS 隧道：代理能否转发 HTTPS CONNECT
curl -sf --max-time 15 -x http://<代理IP>:<代理端口> https://ghcr.io/v2/

# 5. Docker daemon 是否已加载代理
docker info 2>&1 | grep -i proxy

# 6. 检查 daemon.json 是否也有代理（容易被忽略！）
cat /etc/docker/daemon.json | grep -i proxy
```

### 诊断结果决策树

| 步骤 1 | 步骤 2 | 步骤 3 | 步骤 4 | 结论 |
|--------|--------|--------|--------|------|
| FAIL | - | - | - | 代理主机不可达，检查网络/防火墙 |
| PASS | FAIL | - | - | 端口未开放，确认代理服务是否运行 |
| PASS | PASS | FAIL | - | 代理不支持 HTTP 转发或需要认证 |
| PASS | PASS | PASS | FAIL | HTTPS CONNECT 被限制，直接用策略 2（临时 env）|
| PASS | PASS | PASS | PASS | 代理完全可用，用策略 2（临时 env）|

## 第二步：拉取镜像

### 策略 1（推荐）：临时环境变量拉取

**不留任何永久配置，仅对当次命令生效。** 这是最安全的方式。

```bash
# docker compose 方式
HTTP_PROXY=http://<代理IP>:<代理端口> \
HTTPS_PROXY=http://<代理IP>:<代理端口> \
NO_PROXY=localhost,127.0.0.0/8,192.168.0.0/16 \
docker compose pull

# 或单独 docker pull
HTTP_PROXY=http://<代理IP>:<代理端口> \
HTTPS_PROXY=http://<代理IP>:<代理端口> \
docker pull ghcr.io/<org>/<image>:<tag>
```

> **注意**：docker compose 子进程不一定会继承 daemon 级代理，显式注入环境变量更可靠。

如果拉取超时，直接重试 2-3 次，代理连接可能有波动。

**慢速拉取自动升级（阈值 300 秒）：** 如果策略 1 拉取持续 300 秒仍无完成迹象（层进度停滞或极慢），应自动中断并升级到策略 2。原因：shell 级 `HTTP_PROXY` 对 Docker daemon 无效，daemon 需要 systemd 级代理配置才能高效拉取。详见策略 2。

### 策略 2：临时 systemd 代理（策略 1 失败或慢速时）

**触发条件：**
- 策略 1 多次重试仍失败（超时/连接中断）
- 策略 1 拉取持续超过 **300 秒**无完成迹象（层进度停滞或极慢）

**为什么策略 2 更可靠：** Docker daemon 作为 systemd 服务运行，不继承 shell 环境变量。只有通过 systemd drop-in 配置的 `HTTP_PROXY`/`HTTPS_PROXY` 才能被 daemon 识别。策略 1 的 shell 环境变量只影响 `docker` CLI 客户端到 daemon 的通信，不影响 daemon 到 registry 的连接。

**拉取完成后必须清除**（见第四步）。

```bash
# 配置（推荐用 SFTP 写入，避免 heredoc 在 paramiko 中的转义问题）
mkdir -p /etc/systemd/system/docker.service.d

# 方法 A：SFTP 写入（推荐，远程脚本用 paramiko SFTP）
# 写入文件内容：
# [Service]
# Environment="HTTP_PROXY=http://<代理IP>:<代理端口>"
# Environment="HTTPS_PROXY=http://<代理IP>:<代理端口>"
# Environment="NO_PROXY=localhost,127.0.0.0/8,192.168.0.0/16"

# 方法 B：直接 SSH heredoc（交互式 shell 可用）
cat > /etc/systemd/system/docker.service.d/http-proxy.conf << 'EOF'
[Service]
Environment="HTTP_PROXY=http://<代理IP>:<代理端口>"
Environment="HTTPS_PROXY=http://<代理IP>:<代理端口>"
Environment="NO_PROXY=localhost,127.0.0.0/8,192.168.0.0/16"
EOF

# 重启 Docker 使配置生效
systemctl daemon-reload
systemctl restart docker

# 验证代理已加载
docker info 2>&1 | grep -i proxy
# 应输出：
#  HTTP Proxy: http://<代理IP>:<代理端口>
#  HTTPS Proxy: http://<代理IP>:<代理端口>

# 拉取（此时 daemon 直接通过代理连接 registry）
docker compose pull
# 或: docker pull ghcr.io/<org>/<image>:<tag>
```

> **注意：SFTP 优先于 heredoc。** 在 paramiko `exec_command` 中使用 heredoc 时，`<< 'EOF'` 的结束标记可能因 SSH channel 关闭时机而丢失，导致配置文件末尾残留 `EOF` 字符串或命令拼接错误。使用 `sftp.open()` 写入文件是最可靠的方式。

### 策略 3：Registry 镜像加速

适用于 Docker Hub 镜像（对 ghcr.io / quay.io 无效）：

```json
// /etc/docker/daemon.json 中添加 registry-mirrors
{
  "registry-mirrors": [
    "https://docker.fnnas.com",
    "https://registry.hub.docker.com"
  ]
}
```

### 策略 4：离线传输（终极方案）

在有外网访问的机器上拉取并传输：

```bash
# 源机器（指定目标平台架构）
docker pull --platform linux/arm64 ghcr.io/<org>/<image>:<tag>
docker save ghcr.io/<org>/<image>:<tag> -o image.tar

# 传输到目标机器
scp image.tar root@<目标IP>:/tmp/

# 目标机器加载
ssh root@<目标IP> "docker load -i /tmp/image.tar && rm /tmp/image.tar"
```

## 第三步：启动容器

```bash
cd <工作目录>
docker compose up -d

# 等待健康检查
docker inspect --format='{{.State.Health.Status}}' <容器名>
```

## 第四步：部署后清理（重要！）

**拉取成功后默认自动清理所有代理配置。** 脚本会扫描并清除以下三个位置的代理残留：

| 清理位置 | 说明 |
|----------|------|
| systemd drop-in | `/etc/systemd/system/docker.service.d/*.conf`（http-proxy.conf / https-proxy.conf / proxy.conf）|
| daemon.json | `proxies` 字段（fnOS 等 NAS 可能预设）|
| shell 环境 | `/etc/environment`、`/etc/profile.d/*.sh` 中的 `*_PROXY` 变量 |

手动清理命令（当脚本无法使用时）：

```bash
# 1. 删除 systemd drop-in（所有代理相关 conf 文件）
rm -f /etc/systemd/system/docker.service.d/http-proxy.conf
rm -f /etc/systemd/system/docker.service.d/https-proxy.conf
rm -f /etc/systemd/system/docker.service.d/proxy.conf
find /etc/systemd/system/docker.service.d/ -maxdepth 0 -empty -exec rmdir {} \; 2>/dev/null

# 2. 清除 daemon.json 中的 proxies（如果有）
python3 -c "
import json
with open('/etc/docker/daemon.json') as f:
    config = json.load(f)
if 'proxies' in config:
    del config['proxies']
    with open('/etc/docker/daemon.json', 'w') as f:
        json.dump(config, f, indent=2)
    print('proxies removed from daemon.json')
else:
    print('no proxies in daemon.json')
"

# 3. 清除 shell 环境代理变量
sed -i '/[Hh][Tt][Tt][Pp].*[Pp][Rr][Oo][Xx][Yy]/d' /etc/environment
# 检查 profile.d
grep -ril 'proxy' /etc/profile.d/ 2>/dev/null | xargs rm -f

# 4. 重启 Docker
systemctl daemon-reload
systemctl restart docker

# 5. 验证代理已清除
docker info 2>&1 | grep -i proxy
# 应该没有任何 proxy 输出

# 6. 重新启动容器（Docker 重启后容器会停止）
cd <工作目录>
docker compose up -d

# 7. 验证健康检查
curl -sf http://localhost:<端口>/health
```

> **注意：** 使用 `--no-cleanup` 参数可跳过自动清理，保留代理配置供后续拉取使用。

## HTTPS CONNECT 不通时的常见原因

1. **代理类型不匹配** — 端口可能是混合端口（Clash/V2Ray），确认协议是 HTTP 还是 SOCKS5
2. **代理未放行目标域名** — 检查代理规则是否放行了 `ghcr.io`、`*.docker.io`
3. **代理服务端重启/过载** — 等待后重试
4. **DNS 解析问题** — 尝试在 NO_PROXY 中排除目标域名
5. **Docker daemon context deadline exceeded** — curl 测试代理正常但 `docker pull` 超时，说明 daemon 未加载代理。**解决方案：** 使用策略 2（systemd drop-in）配置 daemon 级代理

## 自动化脚本

使用 `scripts/proxy_pull.py` 实现一键诊断 + 临时拉取 + 自动清理：

```bash
# 基本用法（拉取成功后自动清理所有代理配置）
python scripts/proxy_pull.py \
  --host 192.168.1.100 \
  --user root \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/ulsklyc/yuvomi:latest

# 保留代理配置（不自动清理，适合批量拉取多个镜像）
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --no-cleanup

# 仅清理残留代理（不拉取）
python scripts/proxy_pull.py \
  --password-file password.csv \
  --proxy 192.168.123.222:7890 \
  --image ghcr.io/org/image:tag \
  --cleanup-only
```

脚本执行流程：
1. **诊断** → 5 层代理检测（ping / 端口 / HTTP / HTTPS / Docker daemon）
2. **策略 1** → 临时环境变量拉取，实时监控进度
3. **慢速检测** → 超过 `--slow-threshold` 秒（默认 300）且无进度 → 自动中断
4. **策略 2** → SFTP 写入 systemd drop-in → 重启 Docker daemon → 拉取 → 自动清理
5. **清理（默认）** → 删除 systemd drop-in + daemon.json proxies + shell 环境变量 + 重启 Docker

详见 [scripts/proxy_pull.py](scripts/proxy_pull.py)。
