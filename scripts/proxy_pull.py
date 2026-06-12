#!/usr/bin/env python3
"""
proxy_pull.py - 远程 Docker 代理诊断 + 临时拉取 + 自动清理

核心原则：临时优先，用完即清。
- 优先使用临时环境变量拉取镜像（不留永久配置）
- 仅在必要时配置 systemd drop-in，拉取完自动清除
- 拉取成功后默认清理所有代理配置（systemd / daemon.json / shell 环境）
- 支持 --no-cleanup 保留代理配置

用法:
    python proxy_pull.py --password-file password.csv \
        --proxy 192.168.123.222:7890 \
        --image ghcr.io/org/image:tag

    # 拉取后保留代理配置（不自动清理）
    python proxy_pull.py --password-file password.csv \
        --proxy 192.168.123.222:7890 \
        --image ghcr.io/org/image:tag \
        --no-cleanup

    # 仅清理代理（不拉取）
    python proxy_pull.py --password-file password.csv \
        --proxy 192.168.123.222:7890 \
        --image ghcr.io/org/image:tag \
        --cleanup-only
"""

import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import paramiko


def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}")


def read_first_host(csv_path: str) -> dict:
    with open(csv_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        row = next(reader)
        return {
            "ip": row.get("IP地址", row.get("ip", "")).strip(),
            "user": row.get("用户名", row.get("user", "")).strip(),
            "password": row.get("密码", row.get("password", "")).strip(),
            "port": int(row.get("SSH端口", row.get("port", "22")).strip()),
        }


def ssh_exec(ssh, cmd, timeout=120):
    log(f"EXEC: {cmd}")
    stdin, stdout, stderr = ssh.exec_command(cmd, timeout=timeout)
    rc = stdout.channel.recv_exit_status()
    out = stdout.read().decode("utf-8", errors="replace").strip()
    err = stderr.read().decode("utf-8", errors="replace").strip()
    if out:
        for line in out.split("\n"):
            log(f"  {line}")
    if err:
        for line in err.split("\n"):
            log(f"  [stderr] {line}", "WARN")
    return rc, out, err


def diagnose_proxy(ssh, proxy_host, proxy_port):
    """分层诊断代理可用性。"""
    results = {}

    log("诊断 1/5: ping 代理主机")
    rc, out, _ = ssh_exec(ssh, f"ping -c 2 -W 3 {proxy_host} 2>&1 | tail -2")
    results["ping"] = "PASS" if rc == 0 and "0% packet loss" in out else "FAIL"

    log(f"诊断 2/5: nc 检测端口 {proxy_port}")
    rc, out, _ = ssh_exec(ssh, f"nc -zv -w 5 {proxy_host} {proxy_port} 2>&1")
    results["port"] = "PASS" if "succeeded" in out or rc == 0 else "FAIL"

    log("诊断 3/5: HTTP 代理测试")
    rc, out, _ = ssh_exec(
        ssh,
        f"curl -sf --max-time 10 -x http://{proxy_host}:{proxy_port} "
        f"http://httpbin.org/ip && echo HTTP_OK || echo HTTP_FAIL",
    )
    results["http_proxy"] = "PASS" if "HTTP_OK" in out else "FAIL"

    log("诊断 4/5: HTTPS CONNECT 测试")
    rc, out, _ = ssh_exec(
        ssh,
        f"curl -sf --max-time 15 -x http://{proxy_host}:{proxy_port} "
        f"https://ghcr.io/v2/ && echo HTTPS_OK || echo HTTPS_FAIL",
    )
    results["https_proxy"] = "PASS" if "HTTPS_OK" in out else "FAIL"

    log("诊断 5/5: Docker daemon 代理状态")
    rc, out, _ = ssh_exec(ssh, "docker info 2>&1 | grep -i proxy || echo 'NO_PROXY'")
    results["docker_proxy"] = "CONFIGURED" if proxy_host in out else "NOT_CONFIGURED"

    log("=" * 40)
    log("诊断结果汇总:")
    for check, status in results.items():
        log(f"  {check}: {status}")
    log("=" * 40)
    return results


def pull_with_temp_env(ssh, image, proxy_host, proxy_port, retries=3, timeout=600,
                       slow_threshold=300):
    """策略 1（推荐）：用临时环境变量拉取，不留永久配置。
    
    当拉取持续 slow_threshold 秒（默认 300）仍无完成迹象时，
    自动中断并返回 (False, True) 表示"慢速失败"，调用方应升级到策略 2。
    
    原因：shell 级 HTTP_PROXY 不会传递给 Docker daemon（systemd 服务），
    daemon 仍以直连方式尝试连接 registry，在无外网环境下会极慢或超时。
    """
    for attempt in range(1, retries + 1):
        log(f"策略 1: 临时环境变量拉取 (第 {attempt}/{retries} 次)")
        cmd = (
            f"HTTP_PROXY=http://{proxy_host}:{proxy_port} "
            f"HTTPS_PROXY=http://{proxy_host}:{proxy_port} "
            f"NO_PROXY=localhost,127.0.0.0/8,192.168.0.0/16 "
            f"docker pull {image}"
        )
        
        # 使用 channel 方式执行，支持实时监控进度和慢速检测
        transport = ssh.get_transport()
        channel = transport.open_session()
        channel.exec_command(cmd)
        
        start_time = time.time()
        last_progress_time = start_time
        exit_code = None
        output_lines = []
        
        while True:
            # 读取输出
            if channel.recv_ready():
                chunk = channel.recv(4096).decode('utf-8', errors='replace')
                if chunk:
                    output_lines.append(chunk)
                    # 检测是否有新进度（Downloading/Download complete 等关键字）
                    if any(kw in chunk for kw in ['Downloading', 'Download complete',
                                                    'Pull complete', 'Already exists',
                                                    'Verifying Checksum']):
                        last_progress_time = time.time()
                    for line in chunk.strip().split('\n'):
                        if line.strip():
                            log(f"  {line.strip()}")
            
            if channel.recv_stderr_ready():
                chunk = channel.recv_stderr(4096).decode('utf-8', errors='replace')
                if chunk:
                    output_lines.append(chunk)
                    for line in chunk.strip().split('\n'):
                        if line.strip():
                            log(f"  [stderr] {line.strip()}", "WARN")
            
            # 检查是否完成
            if channel.exit_status_ready():
                # 读取剩余输出
                while channel.recv_ready():
                    chunk = channel.recv(4096).decode('utf-8', errors='replace')
                    if chunk:
                        output_lines.append(chunk)
                while channel.recv_stderr_ready():
                    chunk = channel.recv_stderr(4096).decode('utf-8', errors='replace')
                    if chunk:
                        output_lines.append(chunk)
                exit_code = channel.recv_exit_status()
                break
            
            # 慢速检测：超过阈值且无进度
            elapsed = time.time() - start_time
            progress_stale = time.time() - last_progress_time
            
            if elapsed > slow_threshold and progress_stale > 60:
                log(f"拉取已运行 {int(elapsed)} 秒，超过 {slow_threshold}s 阈值且 "
                    f"{int(progress_stale)} 秒无进度，判定为慢速拉取", "WARN")
                log("中断并升级到策略 2（systemd daemon 代理）...", "WARN")
                channel.close()
                return False, True  # (success=False, was_slow=True)
            
            if elapsed > timeout:
                log(f"拉取超时 ({timeout}s)", "ERROR")
                channel.close()
                break
            
            time.sleep(1)
        
        full_output = ''.join(output_lines)
        if exit_code == 0 and "Error" not in full_output:
            log("拉取成功! (临时环境变量，无永久配置)")
            return True, False
        
        if attempt < retries:
            log(f"第 {attempt} 次失败，10 秒后重试...")
            time.sleep(10)
    
    return False, False  # (success=False, was_slow=False)


def pull_with_systemd(ssh, image, proxy_host, proxy_port, timeout=600):
    """策略 2（备选）：临时 systemd drop-in，用完必须清理。
    
    使用 SFTP 写入代理配置文件（比 heredoc 更可靠），
    配置 Docker daemon 级代理后重启 daemon，然后拉取镜像。
    """
    log("策略 2: 配置临时 systemd 代理（SFTP 写入）")

    # 使用 SFTP 写入配置文件（避免 heredoc 在 paramiko 中的转义问题）
    proxy_content = (
        '[Service]\n'
        f'Environment="HTTP_PROXY=http://{proxy_host}:{proxy_port}"\n'
        f'Environment="HTTPS_PROXY=http://{proxy_host}:{proxy_port}"\n'
        'Environment="NO_PROXY=localhost,127.0.0.0/8,192.168.0.0/16"\n'
    )
    
    try:
        # 创建目录
        ssh_exec(ssh, "mkdir -p /etc/systemd/system/docker.service.d")
        
        # SFTP 写入配置
        sftp = ssh.open_sftp()
        with sftp.file('/etc/systemd/system/docker.service.d/http-proxy.conf', 'w') as f:
            f.write(proxy_content)
        sftp.close()
        log("代理配置已通过 SFTP 写入")
    except Exception as e:
        log(f"SFTP 写入失败: {e}", "ERROR")
        return False

    # 重启 Docker
    rc, out, err = ssh_exec(ssh, "systemctl daemon-reload && systemctl restart docker && sleep 5 && echo 'Docker restarted'", timeout=120)
    if rc != 0:
        log(f"Docker 重启失败: {err}", "ERROR")
        return False

    # 验证代理已加载
    rc, out, _ = ssh_exec(ssh, "docker info 2>&1 | grep -i proxy")
    if proxy_host in out:
        log("Docker daemon 代理配置确认成功")
    else:
        log(f"代理可能未生效: {out}", "WARN")

    # 拉取
    log(f"开始拉取 {image}...")
    rc, out, err = ssh_exec(ssh, f"docker pull {image}", timeout=timeout)
    success = rc == 0 and "Error" not in (out + err)
    if success:
        log("拉取成功! (systemd 代理)")
    else:
        log("systemd 代理拉取也失败", "ERROR")

    # 无论成功失败，立即清理 systemd drop-in
    log("立即清理 systemd drop-in...")
    cleanup_systemd(ssh)
    return success


def cleanup_systemd(ssh):
    """清理 systemd drop-in 代理（删除所有 .conf 文件）。"""
    log("清理 systemd drop-in 代理...")
    # 删除所有可能的代理配置文件（不只是 http-proxy.conf）
    ssh_exec(ssh, "rm -f /etc/systemd/system/docker.service.d/http-proxy.conf")
    ssh_exec(ssh, "rm -f /etc/systemd/system/docker.service.d/https-proxy.conf")
    ssh_exec(ssh, "rm -f /etc/systemd/system/docker.service.d/proxy.conf")
    # 如果目录为空则删除目录本身
    ssh_exec(ssh, "find /etc/systemd/system/docker.service.d/ -maxdepth 0 -empty -exec rmdir {} \\; 2>/dev/null || true")
    ssh_exec(ssh, "systemctl daemon-reload && systemctl restart docker && sleep 3")
    log("systemd 代理已清理，Docker 已重启")


def cleanup_daemon_json(ssh):
    """清理 daemon.json 中的 proxies 字段。"""
    log("检查并清理 daemon.json 中的 proxies...")
    rc, out, _ = ssh_exec(ssh, "cat /etc/docker/daemon.json 2>/dev/null || echo '{}'")
    if rc != 0:
        return

    try:
        config = json.loads(out) if out.strip() and out.strip() != "{}" else {}
    except json.JSONDecodeError:
        log("daemon.json 解析失败，跳过", "WARN")
        return

    if "proxies" in config:
        cleanup_script = """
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
"""
        ssh_exec(ssh, cleanup_script)
        ssh_exec(ssh, "systemctl restart docker && sleep 3")
        log("daemon.json proxies 已清理，Docker 已重启")
    else:
        log("daemon.json 无 proxies 字段，无需清理")


def cleanup_env_vars(ssh):
    """清理 shell 环境中的代理变量（/etc/environment、profile.d 等）。"""
    log("检查并清理 shell 代理环境变量...")
    # 检查 /etc/environment
    rc, out, _ = ssh_exec(ssh, "grep -i 'proxy' /etc/environment 2>/dev/null || true")
    if out and "proxy" in out.lower():
        ssh_exec(ssh, "sed -i '/[Hh][Tt][Tt][Pp].*[Pp][Rr][Oo][Xx][Yy]/d' /etc/environment")
        log("已清理 /etc/environment 中的代理变量")
    # 检查 profile.d
    rc, out, _ = ssh_exec(ssh, "grep -ril 'proxy' /etc/profile.d/ 2>/dev/null || true")
    if out:
        for f in out.strip().split('\n'):
            if f.strip():
                ssh_exec(ssh, f"rm -f '{f.strip()}'")
                log(f"已删除 {f.strip()}")
    if not out:
        log("shell 环境无代理变量残留")


def full_cleanup(ssh):
    """完整清理所有代理配置（systemd + daemon.json + shell 环境）。"""
    log("=" * 50)
    log("执行完整代理清理（覆盖 systemd / daemon.json / shell 环境）")
    log("=" * 50)

    # 1. 清理 systemd drop-in
    cleanup_systemd(ssh)

    # 2. 清理 daemon.json proxies
    cleanup_daemon_json(ssh)

    # 3. 清理 shell 环境变量
    cleanup_env_vars(ssh)

    # 4. 最终验证
    log("-" * 50)
    log("最终验证：检查所有代理残留...")
    rc, out, _ = ssh_exec(ssh, "docker info 2>&1 | grep -i proxy || true")
    if not out or "Proxy" not in out:
        log("Docker daemon 代理已完全清除!")
    else:
        log(f"仍有代理残留: {out}", "WARN")

    rc, out, _ = ssh_exec(ssh, "grep -i proxy /etc/systemd/system/docker.service.d/*.conf 2>/dev/null || true")
    if out:
        log(f"systemd drop-in 仍有残留: {out}", "WARN")
    else:
        log("systemd drop-in 代理已清除!")

    log("=" * 50)
    log("代理清理完成")
    log("=" * 50)


def main():
    parser = argparse.ArgumentParser(description="远程 Docker 代理诊断 + 临时拉取 + 自动清理")
    parser.add_argument("--host", help="远程主机 IP（不指定则从 password.csv 读取）")
    parser.add_argument("--user", default="root", help="SSH 用户名")
    parser.add_argument("--password", help="SSH 密码")
    parser.add_argument("--password-file", help="password.csv 路径")
    parser.add_argument("--port", type=int, default=22, help="SSH 端口")
    parser.add_argument("--proxy", required=True, help="代理地址 IP:PORT")
    parser.add_argument("--image", required=True, help="要拉取的镜像")
    parser.add_argument("--diagnose-only", action="store_true", help="仅诊断")
    parser.add_argument("--cleanup", action="store_true", default=True,
                        help="拉取后清理所有代理配置（默认启用）")
    parser.add_argument("--no-cleanup", dest="cleanup", action="store_false",
                        help="拉取后不清理代理配置（保留 systemd drop-in 等）")
    parser.add_argument("--cleanup-only", action="store_true", help="仅执行清理（不拉取）")
    parser.add_argument("--slow-threshold", type=int, default=300,
                        help="策略 1 慢速拉取判定阈值（秒），超过后自动升级到策略 2（默认 300）")
    args = parser.parse_args()

    proxy_parts = args.proxy.rsplit(":", 1)
    if len(proxy_parts) != 2:
        log("代理地址格式错误，应为 IP:PORT", "ERROR")
        sys.exit(1)
    proxy_host, proxy_port = proxy_parts

    if args.password_file:
        creds = read_first_host(args.password_file)
        host_ip = args.host or creds["ip"]
        ssh_user, ssh_pass, ssh_port = creds["user"], creds["password"], creds["port"]
    else:
        if not args.host or not args.password:
            log("必须指定 --host + --password 或 --password-file", "ERROR")
            sys.exit(1)
        host_ip, ssh_user, ssh_pass, ssh_port = args.host, args.user, args.password, args.port

    log(f"目标: {ssh_user}@{host_ip}:{ssh_port}")
    log(f"代理: {proxy_host}:{proxy_port}")

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(hostname=host_ip, port=ssh_port, username=ssh_user,
                     password=ssh_pass, timeout=30, allow_agent=False, look_for_keys=False)
        log("SSH 连接成功")
    except Exception as e:
        log(f"SSH 连接失败: {e}", "ERROR")
        sys.exit(1)

    try:
        if args.cleanup_only:
            full_cleanup(ssh)
            return

        # 诊断
        results = diagnose_proxy(ssh, proxy_host, proxy_port)
        if args.diagnose_only:
            return

        if results["ping"] == "FAIL" or results["port"] == "FAIL":
            log("代理不可达，无法继续", "ERROR")
            sys.exit(1)

        # 拉取：先临时 env，慢速或失败则升级到 systemd
        success, was_slow = pull_with_temp_env(ssh, args.image, proxy_host, proxy_port,
                                                slow_threshold=args.slow_threshold)
        if not success:
            if was_slow:
                log("策略 1 慢速拉取（>300s），升级到策略 2（systemd daemon 代理）...")
            else:
                log("策略 1 失败，升级到策略 2（systemd daemon 代理）...")
            success = pull_with_systemd(ssh, args.image, proxy_host, proxy_port)

        if not success:
            log("所有拉取策略均失败，建议离线传输 (docker save/load)", "ERROR")
            sys.exit(1)

        log(f"镜像 {args.image} 拉取成功!")

        # 清理
        if args.cleanup:
            full_cleanup(ssh)

        log("=" * 40)
        log("完成!")
        log("=" * 40)

    finally:
        ssh.close()


if __name__ == "__main__":
    main()
