#!/usr/bin/env python3
"""公网隧道守护 — Python实现（兼容launchd沙箱）

功能：
  1. 启动认证代理（8091→8090，带密码保护）
  2. 建立 SSH 隧道到 localhost.run（公网URL→8091）
  3. 断线自动重连
  4. 每次重连后通过 Server酱 推送新URL到微信
"""

import subprocess
import sys
import os
import time
import re
import signal

WORK_DIR = "/Users/elonemusk/Desktop/自动化交易系统"
PYTHON = "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
PROXY_PORT = 8093
WEB_PORT = 8092
TUNNEL_LOG = os.path.join(WORK_DIR, "logs", "tunnel.log")
URL_FILE = os.path.join(WORK_DIR, "logs", "tunnel_url.txt")
URL_PREV_FILE = os.path.join(WORK_DIR, "logs", "tunnel_url_prev.txt")

os.makedirs(os.path.join(WORK_DIR, "logs"), exist_ok=True)

def log(msg):
    ts = time.strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(TUNNEL_LOG, 'a') as f:
        f.write(line + "\n")

def start_proxy():
    """启动认证代理"""
    # 检查是否已在运行
    try:
        result = subprocess.run(["lsof", "-ti", f":{PROXY_PORT}"], capture_output=True, text=True, timeout=5)
        if result.stdout.strip():
            log(f"认证代理已在运行 (PID: {result.stdout.strip()})")
            return
    except Exception:
        pass

    log("启动认证代理...")
    proc = subprocess.Popen(
        [PYTHON, os.path.join(WORK_DIR, "tunnel_proxy.py")],
        stdout=open(os.path.join(WORK_DIR, "logs", "tunnel_proxy.log"), 'w'),
        stderr=subprocess.STDOUT,
        cwd=WORK_DIR
    )
    time.sleep(2)
    log(f"认证代理已启动 (PID: {proc.pid})")

def push_url(url):
    """推送URL到微信"""
    # 检查是否是新URL
    old_url = ""
    try:
        with open(URL_PREV_FILE) as f:
            old_url = f.read().strip()
    except Exception:
        pass

    if url == old_url:
        log(f"URL未变化，跳过推送: {url}")
        return

    log(f"推送公网URL到微信: {url}")
    try:
        sys.path.insert(0, WORK_DIR)
        from auto_trading.notifier import send_alert
        send_alert(
            "🌐 公网面板已上线",
            f"手机/微信直接打开：\n{url}/trade2026/\n\n💡 首次访问后自动记住登录状态"
        )
        with open(URL_PREV_FILE, 'w') as f:
            f.write(url)
    except Exception as e:
        log(f"推送失败: {e}")

KEY_PATH = os.path.join(WORK_DIR, ".ssh_localhostrun", "key")

def run_tunnel():
    """建立SSH隧道，返回URL"""
    log("=== 建立 SSH 隧道 ===")

    cmd = [
        "ssh", "-i", KEY_PATH,
        "-o", "StrictHostKeyChecking=no",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-R", f"80:localhost:{PROXY_PORT}",
        "nokey@localhost.run"
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True
    )

    url_found = False
    while True:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue

        line = line.strip()
        if line:
            print(line, flush=True)

        # 提取公网URL
        match = re.search(r'https://[a-z0-9]+\.lhr\.life', line)
        if match and not url_found:
            url = match.group(0)
            url_found = True
            log(f"公网URL: {url}")
            with open(URL_FILE, 'w') as f:
                f.write(url)
            push_url(url)

    return proc.returncode

def main():
    log("═══ 公网隧道守护启动 ═══")
    signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))

    while True:
        try:
            start_proxy()
            ret = run_tunnel()
            log(f"⚠️ SSH隧道断开 (exit={ret})，5秒后重连...")
        except SystemExit:
            log("收到终止信号，退出")
            break
        except Exception as e:
            log(f"❌ 异常: {e}，5秒后重连...")

        time.sleep(5)

if __name__ == "__main__":
    main()
