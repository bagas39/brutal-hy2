# brutal-hy2

Plug-and-play deployment kit, closed-loop bandwidth tuner, and Layer 4 congestion benchmark built on official [HyNetworks/hysteria](https://github.com/HyNetworks/hysteria) (MIT). This repository does not fork or modify Hysteria2; the scripts download upstream release binaries directly and add automated Ubuntu server provisioning, cross-platform client configuration, and empirical Brutal vs BBR tuning.

## Architecture

```text
+------------------------------+  QUIC / UDP 443 (+ hop)  +-----------------------------------+
| Client (Linux/Win/macOS/App) | -----------------------> | Ubuntu VPS (HyNetworks/hysteria)  |
| All Traffic (TCP + UDP)      |  Brutal or BBR + TLS1.3  | :443/udp     -> Hysteria2 QUIC    |
| CLI / v2rayN / v2rayNG       |                          | :20k-50k/udp -> :443 (optional)   |
+------------------------------+                          | :443/tcp     -> HTTPS masquerade  |
                                                          | :80/tcp      -> ACME + redirect   |
                                                          | egress       -> direct internet   |
                                                          +-----------------------------------+
```

- Upstream `HyNetworks/hysteria` provides the QUIC/HTTP3 proxy, Brutal and BBR congestion control, Let's Encrypt ACME (`/var/lib/hysteria/acme`), and HTTPS masquerade (`type: file` static `200 OK` or optional `proxy`).
- `server/setup.sh` provisions the Ubuntu VPS end to end: installs the official binary, tunes kernel sysctl (`rmem_max`/`wmem_max` = 16 MB, `fq` + `bbr`), configures a non-root `hysteria` user with `CAP_NET_BIND_SERVICE`, and manages idempotent `iptables` port-hopping rules inside systemd.
- `client/` relies only on the Python 3.8+ standard library and `curl`, so config generation, tuning, and benchmarking run identically on Ubuntu, Windows, and macOS, while exporting `hysteria2://` URIs for desktop and mobile apps.

### Port Hopping vs Salamander

- **Port Hopping (`--port-hop 20000-50000`)**: optional NAT redirect on the VPS (`20000-50000/udp -> 443`) to counter per-port UDP throttling. It is backward-compatible on the server (clients can connect to `:443` or the hop range concurrently) and leaves HTTP/3 masquerade (`Alt-Svc: h3=":443"`) intact.
- **Salamander (`--obfs`)**: optional UDP packet obfuscation. It is all-or-nothing (every client must share the same `OBFS_PASSWORD`) and hides QUIC headers so active HTTP/3 probes no longer match `Alt-Svc`. Enable it only on networks that block QUIC via DPI.

## Repository Layout

| Path | Role |
| --- | --- |
| `server/.env.example` | Server configuration template (domain, ACME email, password, bandwidth caps, optional `OBFS_PASSWORD` and `PORT_HOP_RANGE`) |
| `server/setup.sh` | Ubuntu VPS installer: official Hysteria2 binary, sysctl tuning, ACME TLS, masquerade, optional port-hop NAT rules, and systemd unit |
| `server/uninstall.sh` | Clean removal of systemd unit, sysctl config, port-hop NAT rules, and optional `--purge` for binary and certs |
| `client/client-config.yaml` | Generic Hysteria2 CLI client template (SOCKS5 `:10808`, HTTP `:10809`) |
| `client/generate-configs.py` | Cross-platform generator for `server/.env`, `client/client-local.yaml`, and `hysteria2://` URI |
| `client/tune-bandwidth.py` | CLI entrypoint for the closed-loop tuner and Layer 4 benchmark |
| `client/tuner/` | Modular tuner package: `config.py` (YAML & process lifecycle), `probe.py` (Ookla/curl DL & UL probes), `solver.py` (pure scoring, bracketing, mode selection), `cli.py` (closed-loop & Linux `tc netem` orchestration) |
| `client/test_tuner.py` | Offline unit tests for config parsing, scoring, bracketing, mode decisions, YAML transitions, and validators |

## Quick Start

### Prerequisites

- An Ubuntu VPS with a domain A record pointing to its public IP and inbound firewall rules allowing **TCP 80**, **TCP 443**, and **UDP 443** (plus **UDP 20000-50000** if using port hopping).
- On the client machine: **Python 3.8+** and **`curl`**.

### 1. Generate configs (Ubuntu, Windows, or macOS)

Run from the repository root:

```bash
python3 client/generate-configs.py --domain "[your-domain]" --email "[your-email]" --port-hop 20000-50000
```

On Windows PowerShell use `python` instead of `python3`. Omit `--port-hop` for standard `:443` only. Other optional flags: `--up 50 --down 50`, `--server-cap 100`, `--masquerade-mode proxy --masquerade-url https://example.com`, `--obfs`, `--name Hysteria2`.

This writes `server/.env` and `client/client-local.yaml` (both gitignored) and prints ready-to-import `hysteria2://` URI(s) (both the port-hop profile and a `:443` fallback when `--port-hop` is set). To reprint the URI(s) later without regenerating credentials, run:

```bash
python3 client/generate-configs.py --print-uri
```

### 2. Deploy on Ubuntu VPS

Copy `server/.env` into `server/` on the VPS, then run:

```bash
sudo bash server/setup.sh
```

Verify the service and HTTPS masquerade:

```bash
sudo systemctl status hysteria-server.service
sudo journalctl -u hysteria-server -n 40 --no-pager
curl -I https://[your-domain]
```

To uninstall:

```bash
sudo bash server/uninstall.sh
# purge binary and certs
```

### 3. Connect from any client

- **Ubuntu / Windows / macOS CLI**: download the official client binary from [HyNetworks/hysteria releases](https://github.com/HyNetworks/hysteria/releases), place it on your `PATH`, and run:
  ```bash
  hysteria client -c client/client-local.yaml
  curl --proxy socks5h://127.0.0.1:10808 https://api.ipify.org
  ```
- **Windows (`v2rayN`)**: copy the `hysteria2://` URI from step 1, press `Ctrl+V` in `v2rayN` (runs on the bundled `sing-box` core), edit the profile to set `Up`/`Down` Mbps (or `0` for BBR), then select `Set system proxy` and `Global` routing.
- **Android (`v2rayNG` / `NekoBox` / `Hiddify`)**: run `python3 client/generate-configs.py --print-uri` to copy the URI(s), import via `+ -> Import config from clipboard` (use a recent `2dust/v2rayNG` GitHub release or `NekoBox` for native Hysteria2 support), verify `Port hopping` (`20000-50000`) if using the hop profile, and set `Up`/`Down` Mbps to `0`/`0` (BBR) on cellular or roaming networks, or use tuned values on fixed Wi-Fi.

## Closed-Loop Bandwidth Tuner & Congestion Lab

Brutal congestion control sends at the configured `bandwidth.up` and `bandwidth.down` rates without backing off on packet loss. Guessing values below the real link leaves throughput unused; overshooting the link saturates router and AP buffers, spiking latency (bufferbloat) and reducing download speed.

Run `client/tune-bandwidth.py` to compare **Direct TCP**, **Hysteria2 BBR (`tx=0`)**, and **Hysteria2 Brutal** on the same target server (it uses `hysteria` from `PATH`, accepts `--hysteria-bin`, or downloads a temporary binary automatically):

```bash
python3 client/tune-bandwidth.py -c client/client-local.yaml
```

By default the script runs in dry-run mode. Pass `--apply` to update `client/client-local.yaml` (`--apply --mode brutal` or `--apply --mode bbr` to force a mode), `--no-direct` to skip the direct baseline, or `--json report.json` to save raw per-trial samples.

### Measurement Methodology

- Selects the nearest working `speedtest.net` (Ookla) HTTPS server in the client's region by default (`--target-region client`) so the full `client -> VPS -> client-region` path is tested, with `--target-region vps`, `--country`, `--search`, custom `--dl-url`/`--ul-url`, and Cloudflare/Hetzner/OVH fallback.
- Computes byte-weighted pure payload throughput: `time_total - time_starttransfer` for download, and `(time_total - time_pretransfer) - ul_ack_rtt` with `-H "Expect:"` for upload, where `ul_ack_rtt` is the minimum of three 64-byte POST probes to the same `/upload` endpoint, cross-checked against the differential slope across two payload sizes.
- Measures `RTprop` idle latency (`min` of 5 samples) and separate download and upload loaded bufferbloat, then brackets both `up` and `down` around their score peak.
- Remaining limits are kept explicit: measurements use a single TCP stream with one repetition per point, so live ISP variance across minutes still applies.

### Controlled Packet-Loss Sweep (Linux)

To compare **Direct TCP**, **BBR**, and **Brutal** under controlled packet loss via `tc netem` on a Linux host (root required; qdisc and temporary `ifb` device are restored in `finally` and on `SIGINT`/`SIGTERM`):

```bash
sudo python3 client/tune-bandwidth.py -c client/client-local.yaml \
  --netem-iface wlan0 --netem-dir both --netem-loss 0,2,5,10 --netem-delay 0 \
  --brutal-up 30 --brutal-down 25 --json netem-report.json
```

- `--netem-dir egress` (default) applies `netem` only to outbound traffic (`root` qdisc). `--netem-dir both` mirrors inbound traffic through a temporary `hy2_ifb0` interface (`ifb` + `matchall` + `mirred`) so both download and upload experience the configured per-direction loss.
- Pass `--brutal-up <mbps> --brutal-down <mbps>` to hold a fixed Brutal cap across all loss levels, or omit them to read from `client/client-local.yaml`. Under heavy loss (`> 0%`), transfers that time out or fall below 5-6 Mbps automatically step down to a `2 MB` payload so sub-2 Mbps Direct TCP throughput is still measured rather than timing out.

### Measured Results (Sample Runs)

Anonymized results recorded on a residential Wi-Fi link routed through a regional VPS.

**1. Overshoot curve vs bufferbloat** (Cloudflare target, 10 MB x2 DL, 25 MB load, 8 MB x2 UL):

| Mode | Idle TTFB | Loaded TTFB | Bufferbloat | DL R1 / R2 (Mbps) | UL R1 / R2 (Mbps) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Direct TCP | 107.2 ms | 118.0 ms | +10.7 ms | 23.1 / 28.4 | 20.8 / 27.2 |
| Hysteria2 BBR (`tx=0`) | 204.5 ms | 467.5 ms | +263.0 ms | 32.0 / 32.7 | 40.2 / 40.5 |
| Brutal `40/40 Mbps` | 218.7 ms | 821.3 ms | +602.6 ms | 35.2 / 34.4 | 32.7 / 33.0 |
| Brutal `50/50 Mbps` | 215.4 ms | 2203.4 ms | +1988.0 ms | 26.4 / 30.4 | 31.8 / 40.2 |
| Brutal `60/60 Mbps` | 221.4 ms | 1691.6 ms | +1470.2 ms | 33.6 / 28.6 | 31.9 / 46.1 |

Pushing Brutal past ~40 Mbps on that link raised loaded bufferbloat from `+263.0 ms` (BBR) to `+1988.0 ms` while cutting download throughput.

**2. Closed-loop tuner run** (regional Ookla HTTPS target via VPS, byte-weighted pure transfer + ACK-corrected UL):

| Profile | Idle Min | DL (Mbps) | DL Bloat | UL (Mbps) | UL Bloat |
| --- | ---: | ---: | ---: | ---: | ---: |
| `DIRECT_TCP` | 134 ms | 26.2 | 268 ms | 24.4 | 9 ms |
| `HY2_BBR` | 233 ms | 21.9 | 258 ms | 41.0 | 520 ms |
| `BRUTAL_45U_25D` | 230 ms | 22.6 | 74 ms | 42.9 | 43 ms |

Both directions converged with two-sided bracketing (`dl_bracketed=True`, `ul_bracketed=True`), reducing upload bufferbloat from `520 ms` (BBR) to `43 ms` while lifting upload throughput above both Direct TCP and BBR on that scan.

**3. Controlled bidirectional packet-loss sweep (`tc netem`)** (Linux Wi-Fi host, `--netem-dir both` via temporary `ifb`, `--netem-delay 0`, regional Ookla HTTPS target via VPS, fixed Brutal cap `30U / 25D` calibrated at `0%` loss):

| Loss (per dir) | Direct TCP DL / UL | Direct Bloat (DL / UL) | Hysteria2 BBR DL / UL | BBR Bloat (DL / UL) | Hysteria2 Brutal DL / UL | Brutal Bloat (DL / UL) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `0%` | 11.3 / 14.6 Mbps | 98 / 150 ms | 18.2 / 50.7 Mbps | 287 / 480 ms | 23.8 / 29.3 Mbps | 89 / 26 ms |
| `2%` | 3.8 / 4.3 Mbps | 13 / 14 ms | 31.5 / 50.8 Mbps | 176 / 192 ms | 22.7 / 26.4 Mbps | 66 / 23 ms |
| `5%` | 1.4 / 5.4 Mbps | 5 / 48 ms | 30.3 / 48.5 Mbps | 286 / 413 ms | 23.7 / 29.0 Mbps | 125 / 126 ms |
| `10%` | 0.5 / 0.7 Mbps | 259 / 117 ms | 27.9 / 45.6 Mbps | 305 / 222 ms | 23.2 / 28.7 Mbps | 186 / 141 ms |

- Direct TCP (CUBIC) collapsed steeply under bidirectional random loss, falling to `0.5 / 0.7 Mbps` at `10%` loss (measured with the `2 MB` fallback payload on `2%` DL and `5%-10%` DL/UL).
- Hysteria2 BBR (`tx=0`) resisted random loss up to `10%` (`27.9 / 45.6 Mbps`), with higher loaded bufferbloat (`176-480 ms`).
- Hysteria2 Brutal (`30U / 25D`) held nearly flat goodput from `0%` to `10%` loss (`23.8 -> 23.2 Mbps` DL, `29.3 -> 28.7 Mbps` UL) while keeping loaded bufferbloat consistently lower than BBR (`66-186 ms` DL, `23-141 ms` UL).
- Limitations: live residential Wi-Fi capacity fluctuated downward temporarily during the `0%` Direct and BBR DL probes before recovering near `31 / 50 Mbps` at `2%-10%` (allowing uncapped BBR to exceed the fixed `30U / 25D` Brutal cap), and `tc netem loss` models independent random packet loss (closest to wireless RF interference) rather than queue-driven congestion drops.

## Testing

Run the offline unit test suite (Python 3.8+ standard library, no network required):

```bash
python3 -m unittest discover -s client -v
```

## License

Licensed under [MIT](LICENSE). Built on official [HyNetworks/hysteria](https://github.com/HyNetworks/hysteria) (MIT), downloaded directly from upstream releases without modification.

## Disclaimer

This project is for educational purposes and networking lab study only. Use it only on networks and hosts you own or have permission to access.
