from __future__ import annotations

import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

HY2_RELEASE_BASE = "https://github.com/HyNetworks/hysteria/releases/latest/download"


def hysteria_asset_name() -> str:
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        go_arch = "amd64"
    elif arch in ("aarch64", "arm64"):
        go_arch = "arm64"
    else:
        raise RuntimeError(f"unsupported arch: {arch}")

    if sys_name == "windows":
        return f"hysteria-windows-{go_arch}.exe"
    if sys_name == "linux":
        return f"hysteria-linux-{go_arch}"
    if sys_name == "darwin":
        return f"hysteria-darwin-{go_arch}"
    raise RuntimeError(f"unsupported os: {sys_name}")


def resolve_hysteria_bin(explicit: str | None, tmp_dir: Path, curl: str) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise RuntimeError(f"hysteria binary not found: {p}")
        return p

    found = shutil.which("hysteria")
    if found:
        return Path(found)

    asset = hysteria_asset_name()
    target = tmp_dir / asset
    url = f"{HY2_RELEASE_BASE}/{asset}"
    print(f"downloading {asset}...", flush=True)
    proc = subprocess.run([curl, "-fsSL", url, "-o", str(target)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to download {url}: {proc.stderr.strip()}")
    if os.name != "nt":
        target.chmod(0o755)
    return target


def parse_client_yaml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    server = re.search(r'^server:\s*"?([^"#\r\n]+)"?', text, re.M)
    auth = re.search(r'^auth:\s*"?([^"#\r\n]+)"?', text, re.M)
    sni = re.search(r'^\s+sni:\s*"?([^"#\r\n]+)"?', text, re.M)
    insecure = re.search(r'^\s+insecure:\s*(true|false)', text, re.M | re.I)
    if not server or not auth:
        raise RuntimeError(f"missing server or auth in {path}")

    srv_val = server.group(1).strip()
    if srv_val.startswith("["):
        host = srv_val.split("]")[0].lstrip("[")
    else:
        host = srv_val.rsplit(":", 1)[0]

    obfs_block = ""
    obfs_match = re.search(r'^obfs:\s*\r?\n(?:[ \t]+.*\r?\n?)*', text, re.M)
    if obfs_match:
        obfs_block = obfs_match.group(0).rstrip()

    bw_up = re.search(r'^\s+up:\s*(\d+)\s*mbps', text, re.M | re.I)
    bw_down = re.search(r'^\s+down:\s*(\d+)\s*mbps', text, re.M | re.I)

    return {
        "server": srv_val,
        "auth": auth.group(1).strip(),
        "sni": sni.group(1).strip() if sni else host,
        "insecure": (insecure.group(1).lower() == "true") if insecure else False,
        "host": host,
        "obfs_block": obfs_block,
        "bw_up": int(bw_up.group(1)) if bw_up else None,
        "bw_down": int(bw_down.group(1)) if bw_down else None,
    }


def update_yaml_bandwidth(path: Path, up_mbps: int | None, down_mbps: int | None) -> None:
    raw = path.read_text(encoding="utf-8")
    text = raw.replace("\r\n", "\n")

    bw_pattern = re.compile(r'^bandwidth:\s*\n(?:[ \t]+[^\n]*\n?)*', re.M)

    if up_mbps is None or down_mbps is None:
        # switch to bbr
        new_text = bw_pattern.sub("", text)
        new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip() + "\n"
    else:
        block = f"bandwidth:\n  up: {up_mbps} mbps\n  down: {down_mbps} mbps\n"
        if bw_pattern.search(text):
            new_text = bw_pattern.sub(block, text, count=1)
        else:
            anchor = re.search(r'^(quic|socks5|http):', text, re.M)
            if anchor:
                idx = anchor.start()
                new_text = text[:idx].rstrip() + "\n\n" + block + "\n" + text[idx:]
            else:
                new_text = text.rstrip() + "\n\n" + block

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_text)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_hysteria(bin_path: Path, tmp_dir: Path, cfg: dict, up_mbps: int | None, down_mbps: int | None):
    port = free_port()
    lines = [
        f'server: "{cfg["server"]}"',
        f'auth: "{cfg["auth"]}"',
        "tls:",
        f'  sni: "{cfg["sni"]}"',
        f'  insecure: {"true" if cfg["insecure"] else "false"}',
    ]
    if cfg["obfs_block"]:
        lines.append(cfg["obfs_block"])
    if up_mbps is not None and down_mbps is not None:
        lines += [
            "bandwidth:",
            f"  up: {up_mbps} mbps",
            f"  down: {down_mbps} mbps",
        ]
    lines += [
        "quic:",
        "  keepAlivePeriod: 15s",
        "  maxIdleTimeout: 60s",
        "socks5:",
        f"  listen: 127.0.0.1:{port}",
    ]

    tag = f"{up_mbps}_{down_mbps}" if up_mbps is not None else "bbr"
    cfg_path = tmp_dir / f"tune_{tag}_{port}.yaml"
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    proc = subprocess.Popen(
        [str(bin_path), "client", "-c", str(cfg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    logs = []
    ready = threading.Event()
    tx_bps = None

    def reader():
        nonlocal tx_bps
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            logs.append(s)
            m = re.search(r'"tx":\s*(\d+)', s)
            if m:
                tx_bps = int(m.group(1))
            if "connected to server" in s.lower() or "socks5" in s.lower():
                ready.set()

    threading.Thread(target=reader, daemon=True).start()

    deadline = time.time() + 15.0
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"hysteria exited early: {' | '.join(logs[-4:])}")
        if ready.is_set():
            time.sleep(0.5)
            break
        time.sleep(0.1)

    if not ready.is_set():
        proc.terminate()
        raise RuntimeError(f"hysteria startup timeout: {' | '.join(logs[-4:])}")

    return proc, f"socks5h://127.0.0.1:{port}", tx_bps


def stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)
