"""Windows 启动前端口检测工具：自动关闭旧的 muse2api 实例，非同类进程占用时给出清晰提示。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from config import Config  # noqa: E402


def _port_in_use(host: str, port: int) -> bool:
    if _listening_pids(port):
        return True
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    family = socket.AF_INET6 if ":" in check_host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host or "127.0.0.1", port))
            return False
        except OSError:
            return True


def _listening_pids(port: int) -> list[int]:
    """查询正在监听指定 TCP 端口的所有本机 PID（仅 Windows）。"""
    out = subprocess.check_output(
        ["netstat", "-ano", "-p", "tcp"], text=True, encoding="utf-8", errors="ignore"
    )
    pids: list[int] = []
    pattern = re.compile(rf"^\s*TCP\s+\S+:{port}\s+\S+\s+LISTENING\s+(\d+)\s*$", re.I)
    self_pid = os.getpid()
    for line in out.splitlines():
        m = pattern.match(line)
        if m:
            pid = int(m.group(1))
            if pid > 0 and pid != self_pid and pid not in pids:
                pids.append(pid)
    return pids


def _describe_process(pid: int) -> dict[str, str]:
    """读取指定 PID 的进程名、父 PID 与命令行。"""
    ps = (
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
        "if($p){[PSCustomObject]@{name=$p.Name;ppid=$p.ParentProcessId;"
        "exe=$p.ExecutablePath;cmd=$p.CommandLine}|ConvertTo-Json -Compress}"
    )
    try:
        raw = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps],
            text=True, encoding="utf-8", errors="ignore", timeout=8,
        ).strip()
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return {"name": "unknown", "ppid": "", "exe": "", "cmd": ""}


def _is_muse2api_process(info: dict[str, str]) -> bool:
    name = (info.get("name") or "").lower()
    exe = (info.get("exe") or "").lower()
    cmd = (info.get("cmd") or "").lower()
    if "python" not in name and "python" not in exe:
        return False
    root_lower = str(ROOT).lower()
    return (root_lower in cmd or root_lower in exe
            or bool(re.search(r"(?:^|[\s\"'\\/])app\.py(?:[\s\"']|$)", cmd)))


def _kill_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )


def ensure_port_ready(host: str, port: int, wait_seconds: float = 6.0) -> int:
    if not _port_in_use(host, port):
        return 0
    pids = _listening_pids(port)
    if not pids:
        print(f"[错误] 端口 {port} 当前不可用，请检查系统端口占用或修改 .env 中的 MUSE2API_PORT。")
        return 2

    blocked: list[tuple[int, dict[str, str]]] = []
    muse_pids: list[tuple[int, dict[str, str]]] = []
    for pid in pids:
        info = _describe_process(pid)
        if _is_muse2api_process(info):
            muse_pids.append((pid, info))
        else:
            blocked.append((pid, info))

    if blocked:
        detail = ", ".join(f"{info.get('name') or '未知进程'} (PID: {pid})" for pid, info in blocked)
        print(f"[错误] 端口 {port} 已被其他程序占用：{detail}。")
        print("[提示] 请先关闭占用该端口的程序，或在 .env 中修改 MUSE2API_PORT 为其他空闲端口。")
        return 2

    for pid, info in muse_pids:
        print(f"[提示] 检测到端口 {port} 已被旧的 muse2api 实例占用 (PID: {pid})，正在停止旧实例...")
        _kill_tree(pid)
        ppid = info.get("ppid")
        if ppid:
            try:
                p_int = int(ppid)
                if p_int > 0 and p_int != os.getppid() and _is_muse2api_process(_describe_process(p_int)):
                    _kill_tree(p_int)
            except (TypeError, ValueError):
                pass

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not _port_in_use(host, port):
            print(f"[提示] 旧实例已清理，端口 {port} 已就绪。")
            return 0
        time.sleep(0.25)

    print(f"[错误] 已尝试终止旧实例，但端口 {port} 仍未释放，请稍后再试。")
    return 2


def main() -> int:
    cfg = Config()
    return ensure_port_ready(cfg.host, cfg.port)


if __name__ == "__main__":
    raise SystemExit(main())
