from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import parse_client_yaml, resolve_hysteria_bin, start_hysteria, stop_proc, update_yaml_bandwidth
from .probe import (
    DL_SIZES,
    UL_SIZES,
    curl_bin,
    measure_profile,
    pick_endpoints,
    probe_isp_baseline,
    probe_server_https,
)
from .solver import (
    detect_dl_plateau,
    dir_score,
    is_bracketed,
    next_dir_target,
    pick_factor,
    recommend_mode,
    round_step,
)


def fmt_ms(v: float | None, dec: int = 0) -> str:
    return f"{v:.{dec}f}ms" if v is not None else "n/a"


def print_row(r: dict) -> None:
    errs = [x for x in (r.get("dl_err"), r.get("ul_err")) if x]
    note = f" [{', '.join(errs)}]" if errs else ""
    print(
        f"{r['label']:<16} | min={fmt_ms(r['idle_min_ms']):>5} | "
        f"DL={r['dl_avg']:5.1f} Mbps ({r['dl1']['mbps']:.1f}/{r['dl2']['mbps']:.1f}, b={fmt_ms(r['dl_bloat_ms']):>5}) | "
        f"UL={r['ul_avg']:5.1f} Mbps ({r['ul1']['mbps']:.1f}/{r['ul2']['mbps']:.1f}, b={fmt_ms(r['ul_bloat_ms']):>5}){note}",
        flush=True,
    )


NETEM_IFB = "hy2_ifb0"
LOSS_FALLBACK_BYTES = 2_000_000


def build_netem_args(loss_pct: float, delay_ms: int = 0) -> list[str]:
    args: list[str] = []
    if delay_ms > 0:
        args += ["delay", f"{delay_ms}ms"]
    if loss_pct > 0:
        args += ["loss", f"{loss_pct}%"]
    return args


def build_clear_netem_cmds(iface: str, direction: str = "both") -> list[list[str]]:
    cmds = [["tc", "qdisc", "del", "dev", iface, "root"]]
    if direction == "both":
        cmds += [
            ["tc", "qdisc", "del", "dev", iface, "ingress"],
            ["ip", "link", "del", NETEM_IFB],
        ]
    return cmds


def build_netem_cmds(
    iface: str,
    loss_pct: float,
    delay_ms: int = 0,
    direction: str = "egress",
) -> list[list[str]]:
    if direction not in ("egress", "both"):
        raise ValueError(f"unsupported netem direction: {direction}")
    netem_args = build_netem_args(loss_pct, delay_ms)
    if not netem_args:
        return []

    cmds = [["tc", "qdisc", "replace", "dev", iface, "root", "netem", *netem_args]]
    if direction == "both":
        cmds += [
            ["ip", "link", "add", NETEM_IFB, "type", "ifb"],
            ["ip", "link", "set", "dev", NETEM_IFB, "up"],
            ["tc", "qdisc", "add", "dev", iface, "handle", "ffff:", "ingress"],
            [
                "tc", "filter", "add", "dev", iface, "parent", "ffff:",
                "protocol", "all", "matchall",
                "action", "mirred", "egress", "redirect", "dev", NETEM_IFB,
            ],
            ["tc", "qdisc", "replace", "dev", NETEM_IFB, "root", "netem", *netem_args],
        ]
    return cmds


def apply_netem(iface: str, loss_pct: float, delay_ms: int = 0, direction: str = "egress") -> None:
    clear_netem(iface, direction)
    cmds = build_netem_cmds(iface, loss_pct, delay_ms, direction)
    if not cmds:
        return
    if direction == "both" and shutil.which("modprobe"):
        # avoid default ifb0
        subprocess.run(["modprobe", "ifb", "numifbs=0"], capture_output=True, text=True)
    try:
        for cmd in cmds:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"tc netem failed on {iface}: {proc.stderr.strip()}")
    except Exception:
        clear_netem(iface, direction)
        raise


def clear_netem(iface: str, direction: str = "both") -> None:
    for cmd in build_clear_netem_cmds(iface, direction):
        subprocess.run(cmd, capture_output=True, text=True)


def parse_loss_list(raw: str) -> list[float]:
    vals = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        v = float(s)
        if v < 0.0 or v > 50.0:
            raise ValueError(f"loss must be 0..50: {v}")
        vals.append(v)
    if not vals:
        raise ValueError("empty --netem-loss list")
    return vals


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Closed-loop Hysteria2 bandwidth tuner and Layer 4 congestion benchmark")
    ap.add_argument("-c", "--config", default="client/client-local.yaml", help="Path to Hysteria2 client YAML config")
    ap.add_argument("--hysteria-bin", default=None, help="Optional path to hysteria binary")
    ap.add_argument("--apply", action="store_true", help="Write recommended bandwidth into the config file")
    ap.add_argument("--mode", choices=("auto", "brutal", "bbr"), default="auto", help="Apply mode when --apply is set")
    ap.add_argument("--no-direct", action="store_true", help="Skip Direct TCP baseline comparison")
    ap.add_argument("--min-mbps", type=int, default=10, help="Lower bound in Mbps")
    ap.add_argument("--max-mbps", type=int, default=1000, help="Upper bound in Mbps")
    ap.add_argument("--max-steps", type=int, default=5, help="Max refinement steps after initial Brutal candidate")
    ap.add_argument("--target-region", choices=("client", "vps"), default="client", help="Pick Ookla server near client (default) or VPS")
    ap.add_argument("--country", default=None, help="Filter Ookla server by ISO-2 country code (e.g. ID, SG)")
    ap.add_argument("--search", default=None, help="Search Ookla server by city, country, or sponsor")
    ap.add_argument("--dl-url", default=None, help="Optional custom download URL")
    ap.add_argument("--ul-url", default=None, help="Optional custom upload URL")
    ap.add_argument("--netem-iface", default=None, help="Linux interface for synthetic packet-loss sweep (requires root)")
    ap.add_argument("--netem-loss", default=None, help="Comma-separated loss percentages for netem sweep (e.g. 0,2,5,10)")
    ap.add_argument("--netem-dir", choices=("egress", "both"), default="egress", help="Netem loss direction: egress only or both via temporary ifb")
    ap.add_argument("--netem-delay", type=int, default=0, help="Optional synthetic delay in ms for netem sweep")
    ap.add_argument("--brutal-up", type=int, default=None, help="Fixed Brutal up Mbps for netem sweep")
    ap.add_argument("--brutal-down", type=int, default=None, help="Fixed Brutal down Mbps for netem sweep")
    ap.add_argument("--json", dest="json_out", default=None, help="Write full raw measurement report to JSON file")
    return ap


def validate_netem_args(args: argparse.Namespace) -> list[float] | None:
    if not args.netem_iface and not args.netem_loss:
        return None
    if not args.netem_iface or not args.netem_loss:
        raise ValueError("both --netem-iface and --netem-loss are required together")
    if platform.system().lower() != "linux":
        raise ValueError("netem sweep requires Linux")
    if getattr(os, "geteuid", lambda: 1)() != 0:
        raise ValueError("netem sweep requires root (sudo)")
    if not shutil.which("tc"):
        raise ValueError("tc (iproute2) not found in PATH")
    if args.netem_dir == "both" and not shutil.which("ip"):
        raise ValueError("ip (iproute2) not found in PATH")
    if args.netem_delay < 0:
        raise ValueError("--netem-delay must be >= 0")
    if not Path(f"/sys/class/net/{args.netem_iface}").exists():
        raise ValueError(f"interface not found: {args.netem_iface}")
    return parse_loss_list(args.netem_loss)


def write_json_report(path_str: str, payload: dict) -> None:
    out_path = Path(path_str)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as jf:
        json.dump(payload, jf, indent=2)
        jf.write("\n")
    print(f"wrote report: {out_path}", flush=True)


def run_netem_sweep(
    args: argparse.Namespace,
    netem_losses: list[float],
    curl: str,
    hy2_bin: Path,
    tmp_dir: Path,
    cfg: dict,
    dl_bytes: int,
    dl_load_bytes: int,
    ul_clean_path: Path,
    ul_load_path: Path,
    ul_tiny_path: Path,
    dl_ep: tuple[str, str, bool],
    ul_url: str,
    isp: dict,
    srv: dict,
    active_procs: list[subprocess.Popen],
) -> int:
    b_up = args.brutal_up or cfg["bw_up"] or 50
    b_down = args.brutal_down or cfg["bw_down"] or 50
    ul_small_path = tmp_dir / "ul_small.bin"
    ul_small_path.write_bytes(os.urandom(LOSS_FALLBACK_BYTES))
    sweep_rows = []

    for loss in netem_losses:
        print(f"\nnetem {args.netem_iface} ({args.netem_dir}): loss={loss:.1f}% delay={args.netem_delay}ms", flush=True)
        apply_netem(args.netem_iface, loss, args.netem_delay, args.netem_dir)
        time.sleep(0.4)

        fb_dl = LOSS_FALLBACK_BYTES if loss > 0 else None
        fb_ul = ul_small_path if loss > 0 else None
        loss_timeout = 30 if loss > 0 else None

        row_direct = None
        if not args.no_direct:
            row_direct = measure_profile(
                curl, f"DIRECT_{loss:g}%", None, dl_bytes, dl_load_bytes,
                ul_clean_path, ul_load_path, ul_tiny_path, dl_ep, ul_url, None,
                fallback_dl_bytes=fb_dl, fallback_ul_path=fb_ul, transfer_timeout=loss_timeout,
            )
            print_row(row_direct)

        p_bbr, px_bbr, tx_bbr = start_hysteria(hy2_bin, tmp_dir, cfg, None, None)
        active_procs.append(p_bbr)
        try:
            row_bbr = measure_profile(
                curl, f"BBR_{loss:g}%", px_bbr, dl_bytes, dl_load_bytes,
                ul_clean_path, ul_load_path, ul_tiny_path, dl_ep, ul_url, tx_bbr,
                fallback_dl_bytes=fb_dl, fallback_ul_path=fb_ul, transfer_timeout=loss_timeout,
            )
            print_row(row_bbr)
        finally:
            stop_proc(p_bbr)
            time.sleep(0.4)

        p_bru, px_bru, tx_bru = start_hysteria(hy2_bin, tmp_dir, cfg, b_up, b_down)
        active_procs.append(p_bru)
        try:
            row_bru = measure_profile(
                curl, f"BRUTAL_{loss:g}%", px_bru, dl_bytes, dl_load_bytes,
                ul_clean_path, ul_load_path, ul_tiny_path, dl_ep, ul_url, tx_bru,
                fallback_dl_bytes=fb_dl, fallback_ul_path=fb_ul, transfer_timeout=loss_timeout,
            )
            print_row(row_bru)
        finally:
            stop_proc(p_bru)
            time.sleep(0.4)

        sweep_rows.append({
            "loss_pct": loss,
            "direction": args.netem_dir,
            "delay_ms": args.netem_delay,
            "brutal_cap": {"up_mbps": b_up, "down_mbps": b_down},
            "direct": row_direct,
            "bbr": row_bbr,
            "brutal": row_bru,
        })

    clear_netem(args.netem_iface, args.netem_dir)
    print("\n| Loss % | Direct DL/UL (Mbps) | BBR DL/UL (Mbps) | Brutal DL/UL (Mbps) |", flush=True)
    print("| --- | --- | --- | --- |", flush=True)
    for sr in sweep_rows:
        d_txt = f"{sr['direct']['dl_avg']:.1f} / {sr['direct']['ul_avg']:.1f}" if sr["direct"] else "n/a"
        b_txt = f"{sr['bbr']['dl_avg']:.1f} / {sr['bbr']['ul_avg']:.1f}"
        r_txt = f"{sr['brutal']['dl_avg']:.1f} / {sr['brutal']['ul_avg']:.1f}"
        print(f"| {sr['loss_pct']:g}% | {d_txt} | {b_txt} | {r_txt} |", flush=True)

    if args.json_out:
        write_json_report(args.json_out, {
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "mode": "netem_sweep",
            "iface": args.netem_iface,
            "direction": args.netem_dir,
            "speedtest_server": dl_ep[0],
            "brutal_cap": {"up_mbps": b_up, "down_mbps": b_down},
            "probes": {"isp": isp, "server_tcp443": srv},
            "sweep": sweep_rows,
        })
    return 0


def run_closed_loop(
    args: argparse.Namespace,
    cfg_path: Path,
    curl: str,
    hy2_bin: Path,
    tmp_dir: Path,
    cfg: dict,
    bbr: dict,
    dl_bytes: int,
    dl_load_bytes: int,
    ul_clean_path: Path,
    ul_load_path: Path,
    ul_tiny_path: Path,
    dl_ep: tuple[str, str, bool],
    ul_url: str,
    isp: dict,
    srv: dict,
    active_procs: list[subprocess.Popen],
) -> int:
    direct: dict | None = None
    if not args.no_direct:
        direct = measure_profile(
            curl, "DIRECT_TCP", None, dl_bytes, dl_load_bytes, ul_clean_path, ul_load_path, ul_tiny_path,
            dl_ep, ul_url, None,
        )
        if direct["dl_avg"] > 0 or direct["ul_avg"] > 0:
            print(f"direct ip: {direct['egress']} (ul_ack_rtt={direct['ul_ack_rtt_ms']:.1f}ms)", flush=True)
            print_row(direct)
        else:
            print("DIRECT_TCP       | unavailable (blocked or unreachable)", flush=True)
            direct = None

    print(f"egress ip: {bbr['egress']} (ul_ack_rtt={bbr['ul_ack_rtt_ms']:.1f}ms)", flush=True)
    print_row(bbr)

    factor, net_class = pick_factor(isp, srv)
    bbr_dl_bloat = bbr["dl_bloat_ms"] if bbr["dl_bloat_ms"] is not None else 200.0
    bbr_ul_bloat = bbr["ul_bloat_ms"] if bbr["ul_bloat_ms"] is not None else 200.0
    dl_bloat_limit = max(700.0, bbr_dl_bloat * 2.5)
    ul_bloat_limit = max(700.0, bbr_ul_bloat * 2.5)

    cur_down = round_step(bbr["dl_avg"] * factor, args.min_mbps, args.max_mbps)
    cur_up = round_step(bbr["ul_avg"] * factor, args.min_mbps, args.max_mbps)

    trials: list[dict] = []
    dl_hist: list[tuple[int, float, float | None, float]] = []
    ul_hist: list[tuple[int, float, float | None, float]] = []
    tested_pairs: dict[tuple[int, int], dict] = {}
    server_tx_cap: float | None = None

    def run_brutal(up_m: int, down_m: int) -> dict:
        nonlocal server_tx_cap
        if (up_m, down_m) in tested_pairs:
            return tested_pairs[(up_m, down_m)]
        p, px, tx = start_hysteria(hy2_bin, tmp_dir, cfg, up_m, down_m)
        active_procs.append(p)
        try:
            res = measure_profile(
                curl, f"BRUTAL_{up_m}U_{down_m}D", px, dl_bytes, dl_load_bytes,
                ul_clean_path, ul_load_path, ul_tiny_path, dl_ep, ul_url, tx,
            )
            res["set_up"] = up_m
            res["set_down"] = down_m
            res["dl_score"] = round(dir_score(res["dl_avg"], res["dl_bloat_ms"], dl_bloat_limit), 2)
            res["ul_score"] = round(dir_score(res["ul_avg"], res["ul_bloat_ms"], ul_bloat_limit), 2)
            res["dl_overshoot"] = res["dl_bloat_ms"] is not None and res["dl_bloat_ms"] > dl_bloat_limit
            res["ul_overshoot"] = res["ul_bloat_ms"] is not None and res["ul_bloat_ms"] > ul_bloat_limit
            if res["tx_mbps"] is not None and res["tx_mbps"] > 0 and res["tx_mbps"] + 1.0 < up_m:
                server_tx_cap = res["tx_mbps"]
            tested_pairs[(up_m, down_m)] = res
            trials.append(res)
            if res["dl_avg"] > 0:
                dl_hist.append((down_m, res["dl_avg"], res["dl_bloat_ms"], res["dl_score"]))
            if res["ul_avg"] > 0:
                ul_hist.append((up_m, res["ul_avg"], res["ul_bloat_ms"], res["ul_score"]))
            print_row(res)
            return res
        finally:
            stop_proc(p)
            time.sleep(0.4)

    # closed-loop bracketing search
    run_brutal(cur_up, cur_down)
    if server_tx_cap is not None:
        print(f"note: server capped upload tx at {server_tx_cap:.1f} Mbps", flush=True)

    steps_run = 0
    for _ in range(max(0, args.max_steps)):
        if not dl_hist or not ul_hist:
            break
        up_cap = int(server_tx_cap) if server_tx_cap is not None else None
        nxt_down, dl_done = next_dir_target(
            dl_hist, bbr["dl_avg"], bbr_dl_bloat, dl_bloat_limit, args.min_mbps, args.max_mbps
        )
        nxt_up, ul_done = next_dir_target(
            ul_hist, bbr["ul_avg"], bbr_ul_bloat, ul_bloat_limit, args.min_mbps, args.max_mbps, hard_cap=up_cap
        )
        if dl_done and ul_done:
            break
        if (nxt_up, nxt_down) in tested_pairs:
            break
        steps_run += 1
        run_brutal(nxt_up, nxt_down)

    best_down = max(dl_hist, key=lambda h: h[3])[0] if dl_hist else cur_down
    best_up = max(ul_hist, key=lambda h: h[3])[0] if ul_hist else cur_up

    # verify combined optimum
    best = tested_pairs[(best_up, best_down)] if (best_up, best_down) in tested_pairs else run_brutal(best_up, best_down)

    dl_bracketed = is_bracketed(dl_hist, args.min_mbps, args.max_mbps)
    ul_bracketed = is_bracketed(ul_hist, args.min_mbps, int(server_tx_cap) if server_tx_cap else args.max_mbps)
    dl_plateau = detect_dl_plateau(dl_hist)

    # decide brutal vs bbr
    auto_choice, reason = recommend_mode(best, bbr, isp["loss_pct"])

    print("\nrecommendation:", flush=True)
    print(
        f"  methodology: byte-weighted pure transfer, RTprop min(5), ACK-corrected UL, "
        f"path={net_class} ({factor:.2f}x), bloat limits DL<{dl_bloat_limit:.0f}ms UL<{ul_bloat_limit:.0f}ms",
        flush=True,
    )
    print(
        f"  convergence: steps={steps_run}, dl_bracketed={dl_bracketed}, ul_bracketed={ul_bracketed}",
        flush=True,
    )
    if dl_plateau:
        print("  note       : download plateaued with low bloat (possible VPS/upstream cap)", flush=True)
    if (best["dl_spread_pct"] or 0.0) > 25.0 or (best["ul_spread_pct"] or 0.0) > 25.0:
        print(
            f"  warning    : high scan variance (DL spread={best['dl_spread_pct']}%, UL spread={best['ul_spread_pct']}%)",
            flush=True,
        )
    if direct is not None:
        print(
            f"  direct tcp : no tunnel "
            f"(DL {direct['dl_avg']:.1f} Mbps b={fmt_ms(direct['dl_bloat_ms'])}, "
            f"UL {direct['ul_avg']:.1f} Mbps b={fmt_ms(direct['ul_bloat_ms'])})",
            flush=True,
        )
    print(
        f"  static hy2 : up={best['set_up']} mbps, down={best['set_down']} mbps "
        f"(DL {best['dl_avg']:.1f} Mbps b={fmt_ms(best['dl_bloat_ms'])}, "
        f"UL {best['ul_avg']:.1f} Mbps b={fmt_ms(best['ul_bloat_ms'])})",
        flush=True,
    )
    print(
        f"  bbr auto   : omit bandwidth block "
        f"(DL {bbr['dl_avg']:.1f} Mbps b={fmt_ms(bbr['dl_bloat_ms'])}, "
        f"UL {bbr['ul_avg']:.1f} Mbps b={fmt_ms(bbr['ul_bloat_ms'])})",
        flush=True,
    )
    if auto_choice == "brutal":
        print(f"  suggested  : brutal ({best['set_up']} mbps up / {best['set_down']} mbps down; {reason})", flush=True)
    else:
        print(f"  suggested  : bbr ({reason})", flush=True)

    applied_mode = None
    if args.apply:
        chosen = auto_choice if args.mode == "auto" else args.mode
        applied_mode = chosen
        if chosen == "bbr":
            update_yaml_bandwidth(cfg_path, None, None)
            print(f"applied to {cfg_path}: removed bandwidth block (BBR mode)", flush=True)
        else:
            update_yaml_bandwidth(cfg_path, best["set_up"], best["set_down"])
            print(
                f"applied to {cfg_path}: up={best['set_up']} mbps, down={best['set_down']} mbps",
                flush=True,
            )
    else:
        print(f"dry-run only; re-run with --apply (or --apply --mode brutal|bbr) to update {cfg_path}", flush=True)

    if args.json_out:
        write_json_report(args.json_out, {
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "platform": platform.platform(),
            "target_server": cfg["server"],
            "sni": cfg["sni"],
            "egress_ip": bbr["egress"],
            "speedtest_server": {
                "label": dl_ep[0],
                "dl_template": dl_ep[1],
                "ul_template": ul_url,
            },
            "probes": {
                "isp": isp,
                "server_tcp443": srv,
            },
            "methodology": {
                "aggregation": "byte-weighted",
                "idle_baseline": "min(5 samples) RTprop",
                "dl_time_formula": "time_total - time_starttransfer",
                "ul_time_formula": "(time_total - time_pretransfer) - min(3x 64B POST ack RTT)",
                "dl_bytes": [dl_bytes, dl_load_bytes],
                "ul_bytes": [ul_clean_path.stat().st_size, ul_load_path.stat().st_size],
                "path_class": net_class,
                "initial_factor": factor,
                "dl_bloat_limit_ms": round(dl_bloat_limit, 2),
                "ul_bloat_limit_ms": round(ul_bloat_limit, 2),
            },
            "direct_baseline": direct,
            "bbr_baseline": bbr,
            "brutal_trials": trials,
            "convergence": {
                "steps_run": steps_run,
                "dl_bracketed": dl_bracketed,
                "ul_bracketed": ul_bracketed,
                "dl_plateau_detected": dl_plateau,
                "server_tx_cap_mbps": server_tx_cap,
            },
            "recommendation": {
                "suggested_mode": auto_choice,
                "reason": reason,
                "static_up_mbps": best["set_up"],
                "static_down_mbps": best["set_down"],
                "applied": bool(args.apply),
                "applied_mode": applied_mode,
            },
        })
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg_path = Path(args.config)
    if not cfg_path.is_file():
        print(f"config not found: {cfg_path}", file=sys.stderr)
        return 1

    try:
        netem_losses = validate_netem_args(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    curl = curl_bin()
    cfg = parse_client_yaml(cfg_path)
    tmp_dir = Path(tempfile.mkdtemp(prefix="hy2_tune_"))
    active_procs: list[subprocess.Popen] = []
    netem_active_iface: str | None = args.netem_iface if netem_losses else None

    # restore netem on signal
    def handle_sig(signum, _frame):
        if netem_active_iface:
            clear_netem(netem_active_iface, args.netem_dir)
        for p in active_procs:
            stop_proc(p)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_sig)

    try:
        print(f"target server: {cfg['server']} (sni={cfg['sni']})", flush=True)
        isp = probe_isp_baseline("1.1.1.1", count=10)
        srv = probe_server_https(curl, cfg["host"], count=5)

        print(
            f"isp probe ({isp['method']}): {isp['recv']}/{isp['sent']} "
            f"loss={isp['loss_pct']:.1f}% avg={fmt_ms(isp['avg_ms'], 1)} jitter={fmt_ms(isp['jitter_ms'], 1)}",
            flush=True,
        )
        print(
            f"server probe (tcp/443): {srv['recv']}/{srv['sent']} "
            f"loss={srv['loss_pct']:.1f}% tcp={fmt_ms(srv['tcp_avg_ms'], 1)} jitter={fmt_ms(srv['tcp_jitter_ms'], 1)}",
            flush=True,
        )

        hy2_bin = resolve_hysteria_bin(args.hysteria_bin, tmp_dir, curl)

        ul_clean_path = tmp_dir / "ul_clean.bin"
        ul_load_path = tmp_dir / "ul_load.bin"
        ul_tiny_path = tmp_dir / "ul_tiny.bin"
        ul_clean_path.write_bytes(os.urandom(UL_SIZES[0]))
        ul_load_path.write_bytes(os.urandom(UL_SIZES[1]))
        ul_tiny_path.write_bytes(b"0" * 64)

        # bbr capacity baseline
        proc, proxy, tx_bps = start_hysteria(hy2_bin, tmp_dir, cfg, None, None)
        active_procs.append(proc)
        try:
            dl_bytes = DL_SIZES[0]
            dl_load_bytes = DL_SIZES[1]

            # pick server and warm
            dl_ep, ul_url, warm = pick_endpoints(
                curl, proxy, dl_bytes, tmp_dir, args.target_region, args.search, args.country, args.dl_url, args.ul_url
            )
            if warm["ok"] and warm["pure_sec"] < 0.8:
                dl_bytes = DL_SIZES[1]
                dl_load_bytes = DL_SIZES[2]
                ul_clean_path.write_bytes(os.urandom(UL_SIZES[1]))
                ul_load_path.write_bytes(os.urandom(UL_SIZES[2]))
                first_dl = None
            else:
                first_dl = warm

            print(
                f"speedtest: {dl_ep[0]} (DL {dl_bytes // 1_000_000}MB+{dl_load_bytes // 1_000_000}MB / "
                f"UL {ul_clean_path.stat().st_size // 1_000_000}MB+{ul_load_path.stat().st_size // 1_000_000}MB)",
                flush=True,
            )

            # synthetic netem loss sweep
            if netem_losses:
                stop_proc(proc)
                time.sleep(0.4)
                return run_netem_sweep(
                    args, netem_losses, curl, hy2_bin, tmp_dir, cfg,
                    dl_bytes, dl_load_bytes, ul_clean_path, ul_load_path, ul_tiny_path,
                    dl_ep, ul_url, isp, srv, active_procs,
                )

            bbr = measure_profile(
                curl, "HY2_BBR", proxy, dl_bytes, dl_load_bytes, ul_clean_path, ul_load_path, ul_tiny_path,
                dl_ep, ul_url, tx_bps, first_dl=first_dl,
            )
        finally:
            stop_proc(proc)
            time.sleep(0.4)

        if bbr["dl_avg"] <= 0 or bbr["ul_avg"] <= 0:
            detail = ", ".join(x for x in (bbr["dl_err"], bbr["ul_err"]) if x) or "transfer failed"
            print(f"bbr baseline failed ({detail}); check tunnel connectivity", file=sys.stderr)
            return 1

        return run_closed_loop(
            args, cfg_path, curl, hy2_bin, tmp_dir, cfg, bbr,
            dl_bytes, dl_load_bytes, ul_clean_path, ul_load_path, ul_tiny_path,
            dl_ep, ul_url, isp, srv, active_procs,
        )
    finally:
        if netem_active_iface:
            clear_netem(netem_active_iface, args.netem_dir)
        for p in active_procs:
            stop_proc(p)
        shutil.rmtree(tmp_dir, ignore_errors=True)
