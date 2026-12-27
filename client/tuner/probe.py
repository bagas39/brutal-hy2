from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import statistics
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

# default payload sizes
DL_SIZES = (10_000_000, 25_000_000, 50_000_000)
UL_SIZES = (8_000_000, 16_000_000, 24_000_000)
OOKLA_SERVERS_API = "https://www.speedtest.net/api/js/servers?engine=js&https_functional=true&limit=10"
DEVNULL = "NUL" if os.name == "nt" else "/dev/null"
FALLBACK_DL_ENDPOINTS = (
    ("cloudflare", "https://speed.cloudflare.com/__down?bytes={nbytes}", False),
    ("hetzner-sin", "https://sin-speed.hetzner.com/100MB.bin", True),
    ("ovh", "https://proof.ovh.net/files/100Mb.dat", True),
)
FALLBACK_UL_URL = "https://speed.cloudflare.com/__up"


def curl_bin() -> str:
    if os.name == "nt":
        found = shutil.which("curl.exe") or shutil.which("curl")
    else:
        found = shutil.which("curl")
    if not found:
        raise RuntimeError("curl not found in PATH")
    return found


def format_url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def mean_jitter(samples: list[float]) -> float | None:
    if len(samples) < 2:
        return None
    return statistics.mean(abs(samples[i] - samples[i - 1]) for i in range(1, len(samples)))


def probe_tcp(host: str, port: int, count: int = 8, timeout: float = 2.5) -> dict:
    rtts = []
    for _ in range(count):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                rtts.append((time.perf_counter() - t0) * 1000.0)
        except OSError:
            pass
        time.sleep(0.15)
    loss_pct = ((count - len(rtts)) / count) * 100.0
    return {
        "method": f"tcp/{port}",
        "sent": count,
        "recv": len(rtts),
        "loss_pct": loss_pct,
        "avg_ms": statistics.mean(rtts) if rtts else None,
        "jitter_ms": mean_jitter(rtts),
    }


def probe_isp_baseline(target: str = "1.1.1.1", count: int = 10) -> dict:
    if os.name == "nt":
        cmd = ["ping", "-n", str(count), "-w", "2000", target]
    elif platform.system().lower() == "darwin":
        cmd = ["ping", "-c", str(count), "-W", "2000", target]
    else:
        cmd = ["ping", "-c", str(count), "-W", "2", target]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        out = proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""

    # localized ping output
    rtts = [float(m) for m in re.findall(r"(?:time|waktu|zeit|temps)[=<]\s*(\d+(?:\.\d+)?)\s*ms", out, re.I)]
    if rtts:
        return {
            "method": "icmp",
            "sent": count,
            "recv": len(rtts),
            "loss_pct": ((count - len(rtts)) / count) * 100.0,
            "avg_ms": statistics.mean(rtts),
            "jitter_ms": mean_jitter(rtts),
        }

    # fallback tcp probe
    return probe_tcp(target, 443, count=8)


def probe_server_https(curl: str, host: str, count: int = 5) -> dict:
    url_host = format_url_host(host)
    tcp_ms = []
    ttfb_ms = []
    ok = 0
    for _ in range(count):
        proc = subprocess.run(
            [
                curl, "-s", "-o", DEVNULL, "--max-time", "6",
                "-w", "%{http_code} %{time_connect} %{time_starttransfer}",
                f"https://{url_host}/",
            ],
            capture_output=True,
            text=True,
        )
        parts = proc.stdout.strip().split()
        if proc.returncode == 0 and len(parts) == 3 and parts[0] != "000":
            ok += 1
            tcp_ms.append(float(parts[1]) * 1000.0)
            ttfb_ms.append(float(parts[2]) * 1000.0)
        time.sleep(0.15)
    return {
        "sent": count,
        "recv": ok,
        "loss_pct": ((count - ok) / count) * 100.0,
        "tcp_avg_ms": statistics.mean(tcp_ms) if tcp_ms else None,
        "tcp_jitter_ms": mean_jitter(tcp_ms),
        "ttfb_avg_ms": statistics.mean(ttfb_ms) if ttfb_ms else None,
    }


def proxy_flags(proxy: str | None) -> list[str]:
    if proxy:
        return ["-x", proxy]
    return ["--noproxy", "*"]


def curl_ttfb(curl: str, proxy: str | None) -> float | None:
    cmd = [curl, "-s", "-o", DEVNULL, "--max-time", "10", "-w", "%{http_code} %{time_starttransfer}"]
    cmd += proxy_flags(proxy)
    cmd.append("https://1.1.1.1/cdn-cgi/trace")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    parts = proc.stdout.strip().split()
    if proc.returncode == 0 and len(parts) == 2 and parts[0] == "200":
        return float(parts[1]) * 1000.0
    return None


def curl_egress_ip(curl: str, proxy: str | None) -> str:
    cmd = [curl, "-s", "--max-time", "10"]
    cmd += proxy_flags(proxy)
    cmd.append("https://1.1.1.1/cdn-cgi/trace")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    m = re.search(r"^ip=(.+)$", proc.stdout, re.M)
    return m.group(1).strip() if m else "unknown"


def curl_download(
    curl: str,
    proxy: str | None,
    nbytes: int,
    endpoint: tuple[str, str, bool],
    retries: int = 1,
    max_time: int = 45,
) -> dict:
    _, tpl, use_range = endpoint
    last_code = "000"
    for attempt in range(retries + 1):
        url = tpl.format(nbytes=nbytes, nocache=uuid.uuid4().hex)
        cmd = [
            curl, "-s", "-L", "-o", DEVNULL, "--max-time", str(max_time),
            "-w", "%{http_code} %{size_download} %{time_starttransfer} %{time_total}",
        ]
        if use_range:
            cmd += ["-r", f"0-{nbytes - 1}"]
        cmd += proxy_flags(proxy)
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        parts = proc.stdout.strip().split()
        if proc.returncode == 0 and len(parts) == 4:
            last_code = parts[0]
            size_b = float(parts[1])
            t_start = float(parts[2])
            t_total = float(parts[3])
            if last_code in ("200", "206") and size_b >= nbytes * 0.9:
                # exclude handshake latency
                pure_sec = t_total - t_start
                if pure_sec <= 0.05:
                    pure_sec = t_total
                mbps = (size_b * 8.0) / (pure_sec * 1_000_000.0) if pure_sec > 0 else 0.0
                return {
                    "ok": True,
                    "http_code": last_code,
                    "bytes": int(size_b),
                    "ttfb_ms": round(t_start * 1000.0, 2),
                    "total_sec": round(t_total, 4),
                    "pure_sec": round(pure_sec, 4),
                    "mbps": round(mbps, 3),
                }
        if attempt < retries:
            time.sleep(1.5)
    return {
        "ok": False,
        "http_code": last_code,
        "bytes": 0,
        "ttfb_ms": None,
        "total_sec": 0.0,
        "pure_sec": 0.0,
        "mbps": 0.0,
    }


def probe_ul_ack_rtt(curl: str, proxy: str | None, ul_tpl: str, tiny_path: Path, count: int = 3) -> float:
    samples = []
    for _ in range(count):
        url = ul_tpl.format(nocache=uuid.uuid4().hex)
        cmd = [
            curl, "-s", "-o", DEVNULL, "--max-time", "10",
            "-X", "POST", "--data-binary", f"@{tiny_path}",
            "-H", "Content-Type: application/octet-stream",
            "-H", "Expect:",
            "-w", "%{http_code} %{time_pretransfer} %{time_total}",
        ]
        cmd += proxy_flags(proxy)
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        parts = proc.stdout.strip().split()
        if proc.returncode == 0 and len(parts) == 3 and parts[0].startswith("2"):
            ack = float(parts[2]) - float(parts[1])
            if ack > 0:
                samples.append(ack)
    return min(samples) if samples else 0.0


def curl_upload(
    curl: str,
    proxy: str | None,
    payload_path: Path,
    ul_tpl: str,
    ack_rtt_sec: float = 0.0,
    retries: int = 1,
    max_time: int = 50,
) -> dict:
    last_code = "000"
    for attempt in range(retries + 1):
        url = ul_tpl.format(nocache=uuid.uuid4().hex)
        cmd = [
            curl, "-s", "-o", DEVNULL, "--max-time", str(max_time),
            "-X", "POST", "--data-binary", f"@{payload_path}",
            "-H", "Content-Type: application/octet-stream",
            "-H", "Expect:",
            "-w", "%{http_code} %{size_upload} %{time_pretransfer} %{time_total}",
        ]
        cmd += proxy_flags(proxy)
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        parts = proc.stdout.strip().split()
        if proc.returncode == 0 and len(parts) == 4:
            last_code = parts[0]
            if last_code.startswith("2"):
                size_b = float(parts[1])
                t_pre = float(parts[2])
                t_total = float(parts[3])
                # exclude handshake and ack
                raw_sec = t_total - t_pre
                if raw_sec <= 0.05:
                    raw_sec = t_total
                if ack_rtt_sec > 0 and raw_sec > ack_rtt_sec * 1.5:
                    pure_sec = raw_sec - ack_rtt_sec
                else:
                    pure_sec = raw_sec
                mbps = (size_b * 8.0) / (pure_sec * 1_000_000.0) if pure_sec > 0 else 0.0
                return {
                    "ok": True,
                    "http_code": last_code,
                    "bytes": int(size_b),
                    "pretransfer_ms": round(t_pre * 1000.0, 2),
                    "ack_rtt_ms": round(ack_rtt_sec * 1000.0, 2),
                    "total_sec": round(t_total, 4),
                    "raw_sec": round(raw_sec, 4),
                    "pure_sec": round(pure_sec, 4),
                    "mbps": round(mbps, 3),
                }
        if attempt < retries:
            time.sleep(1.5)
    return {
        "ok": False,
        "http_code": last_code,
        "bytes": 0,
        "pretransfer_ms": None,
        "ack_rtt_ms": round(ack_rtt_sec * 1000.0, 2),
        "total_sec": 0.0,
        "raw_sec": 0.0,
        "pure_sec": 0.0,
        "mbps": 0.0,
    }


def discover_ookla_servers(
    curl: str,
    proxy: str | None,
    search: str | None = None,
    country: str | None = None,
) -> list[dict]:
    url = OOKLA_SERVERS_API
    if search:
        url += "&search=" + urllib.parse.quote(search)
    cmd = [curl, "-s", "--max-time", "12"]
    cmd += proxy_flags(proxy)
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
        if not isinstance(data, list):
            return []
        if country:
            cc = country.strip().upper()
            data = [s for s in data if str(s.get("cc", "")).upper() == cc]
        return data
    except json.JSONDecodeError:
        return []


def pick_endpoints(
    curl: str,
    proxy: str,
    nbytes: int,
    tmp_dir: Path,
    target_region: str,
    search: str | None,
    country: str | None,
    custom_dl: str | None,
    custom_ul: str | None,
) -> tuple[tuple[str, str, bool], str, dict]:
    if custom_dl:
        ep = ("custom", custom_dl, "{nbytes}" not in custom_dl)
        res = curl_download(curl, proxy, nbytes, ep, retries=0)
        if res["ok"]:
            return ep, (custom_ul or FALLBACK_UL_URL), res
        raise RuntimeError(f"custom download url failed (http {res['http_code']})")

    # discover ookla target servers
    discover_proxy = proxy if target_region == "vps" else None
    servers = discover_ookla_servers(curl, discover_proxy, search=search, country=country)
    if not servers and discover_proxy is None:
        servers = discover_ookla_servers(curl, proxy, search=search, country=country)

    probe_ul = tmp_dir / "ul_probe.bin"
    probe_ul.write_bytes(os.urandom(262_144))

    errs = []
    for srv in servers:
        host = str(srv.get("host", "")).strip()
        if not host:
            continue
        sponsor = str(srv.get("sponsor", host)).strip()
        city = str(srv.get("name", "")).strip()
        cc = str(srv.get("cc", "")).strip().upper()
        loc = ", ".join(x for x in (city, cc) if x)
        label = f"ookla:{sponsor} ({loc})" if loc else f"ookla:{sponsor}"
        dl_ep = (label, f"https://{host}/download?nocache={{nocache}}&size={{nbytes}}", False)
        ul_tpl = custom_ul or f"https://{host}/upload?nocache={{nocache}}"

        # verify upload then download
        u_res = curl_upload(curl, proxy, probe_ul, ul_tpl, retries=0)
        if not u_res["ok"]:
            errs.append(f"{host}:ul={u_res['http_code']}")
            continue
        d_res = curl_download(curl, proxy, nbytes, dl_ep, retries=0)
        if d_res["ok"]:
            return dl_ep, ul_tpl, d_res
        errs.append(f"{host}:dl={d_res['http_code']}")

    # fallback cdn endpoints
    for ep in FALLBACK_DL_ENDPOINTS:
        d_res = curl_download(curl, proxy, nbytes, ep, retries=0)
        if d_res["ok"]:
            return ep, (custom_ul or FALLBACK_UL_URL), d_res
        errs.append(f"{ep[0]}={d_res['http_code']}")

    raise RuntimeError(f"all speedtest endpoints failed ({', '.join(errs[:6])})")


def run_loaded_transfer(curl: str, proxy: str | None, worker_fn, max_probes: int = 5) -> tuple[dict, list[float]]:
    holder = [None]
    loaded_samples: list[float] = []
    done_evt = threading.Event()

    def worker():
        try:
            holder[0] = worker_fn()
        finally:
            done_evt.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    time.sleep(0.4)
    for _ in range(max_probes):
        if done_evt.is_set():
            break
        v = curl_ttfb(curl, proxy)
        if v is not None:
            loaded_samples.append(round(v, 2))
    t.join(timeout=110)
    res = holder[0] if holder[0] is not None else {
        "ok": False,
        "http_code": "000",
        "bytes": 0,
        "ttfb_ms": None,
        "pretransfer_ms": None,
        "ack_rtt_ms": 0.0,
        "total_sec": 0.0,
        "raw_sec": 0.0,
        "pure_sec": 0.0,
        "mbps": 0.0,
    }
    return res, loaded_samples


def byte_weighted_mbps(samples: list[dict]) -> float:
    valid = [s for s in samples if s and s["ok"] and s["pure_sec"] > 0 and s["bytes"] > 0]
    if not valid:
        return 0.0
    total_b = sum(s["bytes"] for s in valid)
    total_s = sum(s["pure_sec"] for s in valid)
    return (total_b * 8.0) / (total_s * 1_000_000.0) if total_s > 0 else 0.0


def spread_pct(a: dict | None, b: dict | None, avg: float) -> float | None:
    if not a or not b or not a["ok"] or not b["ok"] or avg <= 0:
        return None
    return round(abs(a["mbps"] - b["mbps"]) / avg * 100.0, 1)


def measure_profile(
    curl: str,
    label: str,
    proxy: str | None,
    dl_bytes: int,
    dl_load_bytes: int,
    ul_clean_path: Path,
    ul_load_path: Path,
    ul_tiny_path: Path,
    dl_ep: tuple[str, str, bool],
    ul_url: str,
    tx_bps: int | None,
    first_dl: dict | None = None,
    fallback_dl_bytes: int | None = None,
    fallback_ul_path: Path | None = None,
    transfer_timeout: int | None = None,
) -> dict:
    egress = curl_egress_ip(curl, proxy)

    # rtprop min idle baseline
    idle_samples = [round(v, 2) for v in (curl_ttfb(curl, proxy) for _ in range(5)) if v is not None]
    idle_min_ms = min(idle_samples) if idle_samples else None
    idle_med_ms = statistics.median(idle_samples) if idle_samples else None

    # measure upload ack rtt
    ul_ack_sec = probe_ul_ack_rtt(curl, proxy, ul_url, ul_tiny_path, count=3)

    dl_max_t = transfer_timeout or 45
    ul_max_t = transfer_timeout or 50
    dl_retries = 0 if fallback_dl_bytes else 1
    ul_retries = 0 if fallback_ul_path else 1

    # uncontended then loaded download
    dl1 = first_dl if first_dl is not None else curl_download(
        curl, proxy, dl_bytes, dl_ep, retries=dl_retries, max_time=dl_max_t
    )
    dl_use_fb = False
    if not dl1["ok"] and dl1["http_code"] in ("000", "200", "206") and fallback_dl_bytes and fallback_dl_bytes < dl_bytes:
        # small fallback payload
        dl1 = curl_download(curl, proxy, fallback_dl_bytes, dl_ep, retries=0, max_time=90)
        dl_use_fb = True

    dl2_bytes = dl_load_bytes
    dl2_timeout = max(dl_max_t, 50)
    if fallback_dl_bytes and (dl_use_fb or (dl1["ok"] and dl1["mbps"] < 6.0)):
        dl2_bytes = fallback_dl_bytes
        dl2_timeout = 90
    dl2, dl_loaded = run_loaded_transfer(
        curl, proxy, lambda: curl_download(curl, proxy, dl2_bytes, dl_ep, retries=dl_retries, max_time=dl2_timeout)
    )
    if not dl2["ok"] and dl2["http_code"] in ("000", "200", "206") and fallback_dl_bytes and dl2_bytes > fallback_dl_bytes:
        dl2, dl_loaded = run_loaded_transfer(
            curl, proxy, lambda: curl_download(curl, proxy, fallback_dl_bytes, dl_ep, retries=0, max_time=90)
        )
    dl_avg = byte_weighted_mbps([dl1, dl2])
    dl_loaded_med = statistics.median(dl_loaded) if dl_loaded else None
    dl_bloat = max(0.0, dl_loaded_med - idle_min_ms) if (dl_loaded_med is not None and idle_min_ms is not None) else None

    # uncontended then loaded upload
    ul1 = curl_upload(
        curl, proxy, ul_clean_path, ul_url, ack_rtt_sec=ul_ack_sec, retries=ul_retries, max_time=ul_max_t
    )
    ul_use_fb = False
    if (
        not ul1["ok"]
        and ul1["http_code"] == "000"
        and fallback_ul_path is not None
        and fallback_ul_path.stat().st_size < ul_clean_path.stat().st_size
    ):
        # small fallback payload
        ul1 = curl_upload(curl, proxy, fallback_ul_path, ul_url, ack_rtt_sec=ul_ack_sec, retries=0, max_time=90)
        ul_use_fb = True

    ul2_path = ul_load_path
    ul2_timeout = max(ul_max_t, 50)
    if fallback_ul_path is not None and (ul_use_fb or (ul1["ok"] and ul1["mbps"] < 5.0)):
        ul2_path = fallback_ul_path
        ul2_timeout = 90
    ul2, ul_loaded = run_loaded_transfer(
        curl,
        proxy,
        lambda: curl_upload(
            curl, proxy, ul2_path, ul_url, ack_rtt_sec=ul_ack_sec, retries=ul_retries, max_time=ul2_timeout
        ),
    )
    if (
        not ul2["ok"]
        and ul2["http_code"] == "000"
        and fallback_ul_path is not None
        and ul2_path != fallback_ul_path
    ):
        ul2, ul_loaded = run_loaded_transfer(
            curl,
            proxy,
            lambda: curl_upload(
                curl, proxy, fallback_ul_path, ul_url, ack_rtt_sec=ul_ack_sec, retries=0, max_time=90
            ),
        )
    ul_avg = byte_weighted_mbps([ul1, ul2])
    ul_loaded_med = statistics.median(ul_loaded) if ul_loaded else None
    ul_bloat = max(0.0, ul_loaded_med - idle_min_ms) if (ul_loaded_med is not None and idle_min_ms is not None) else None

    # differential upload cross-check
    ul_diff_mbps = None
    if ul1["ok"] and ul2 and ul2["ok"] and ul2["bytes"] > ul1["bytes"]:
        dt = ul2["raw_sec"] - ul1["raw_sec"]
        if dt > 0.15:
            ul_diff_mbps = round(((ul2["bytes"] - ul1["bytes"]) * 8.0) / (dt * 1_000_000.0), 2)

    return {
        "label": label,
        "egress": egress,
        "tx_mbps": round(tx_bps * 8.0 / 1_000_000.0, 2) if tx_bps is not None else None,
        "idle_min_ms": round(idle_min_ms, 2) if idle_min_ms is not None else None,
        "idle_med_ms": round(idle_med_ms, 2) if idle_med_ms is not None else None,
        "idle_samples_ms": idle_samples,
        "ul_ack_rtt_ms": round(ul_ack_sec * 1000.0, 2),
        "dl_loaded_samples_ms": dl_loaded,
        "dl_bloat_ms": round(dl_bloat, 2) if dl_bloat is not None else None,
        "ul_loaded_samples_ms": ul_loaded,
        "ul_bloat_ms": round(ul_bloat, 2) if ul_bloat is not None else None,
        "dl1": dl1,
        "dl2": dl2,
        "dl_avg": round(dl_avg, 2),
        "dl_spread_pct": spread_pct(dl1, dl2, dl_avg),
        "ul1": ul1,
        "ul2": ul2,
        "ul_avg": round(ul_avg, 2),
        "ul_diff_mbps": ul_diff_mbps,
        "ul_spread_pct": spread_pct(ul1, ul2, ul_avg),
        "dl_err": None if dl_avg > 0 else f"dl http {dl1['http_code']}/{dl2['http_code'] if dl2 else '000'}",
        "ul_err": None if ul_avg > 0 else f"ul http {ul1['http_code']}/{ul2['http_code'] if ul2 else '000'}",
    }
