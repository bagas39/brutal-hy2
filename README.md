# brutal-hy2

Layer 4 congestion control deployment kit, closed-loop bandwidth tuner, and packet-loss benchmark built on official [HyNetworks/hysteria](https://github.com/HyNetworks/hysteria).

Standard TCP connections treat random wireless packet loss as network congestion and slash their sending rate. Hysteria2 Brutal keeps sending at a configured target rate instead, but guessing that rate blindly either leaves bandwidth unused or floods router buffers with severe latency. `brutal-hy2` downloads upstream Hysteria2 binaries without forking or modifying them, automates Ubuntu server setup, generates cross-platform client configs, and measures the link to find safe Brutal limits compared against Direct TCP and BBR.

## Results

All numbers below were measured on a residential Wi-Fi link routed through a regional VPS against HTTPS test servers.

### Bidirectional Packet Loss, 0% to 10% Each Way

Controlled random packet loss was injected on both download and upload directions using Linux `tc netem` with zero added delay. Hysteria2 Brutal held a fixed target of 30 Mbps upload and 25 Mbps download calibrated at 0% loss:

| Loss Each Way | Direct TCP Download / Upload | Direct Bloat | Hysteria2 BBR Download / Upload | BBR Bloat | Hysteria2 Brutal Download / Upload | Brutal Bloat |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `0%` | `11.3 / 14.6 Mbps` | `98 / 150 ms` | `18.2 / 50.7 Mbps` | `287 / 480 ms` | `23.8 / 29.3 Mbps` | `89 / 26 ms` |
| `2%` | `3.8 / 4.3 Mbps` | `13 / 14 ms` | `31.5 / 50.8 Mbps` | `176 / 192 ms` | `22.7 / 26.4 Mbps` | `66 / 23 ms` |
| `5%` | `1.4 / 5.4 Mbps` | `5 / 48 ms` | `30.3 / 48.5 Mbps` | `286 / 413 ms` | `23.7 / 29.0 Mbps` | `125 / 126 ms` |
| `10%` | `0.5 / 0.7 Mbps` | `259 / 117 ms` | `27.9 / 45.6 Mbps` | `305 / 222 ms` | `23.2 / 28.7 Mbps` | `186 / 141 ms` |

Direct TCP using CUBIC collapsed from `11.3 / 14.6 Mbps` down to `0.5 / 0.7 Mbps` at 10% loss. Hysteria2 BBR resisted packet loss up to 10% and reached higher uncapped speeds, at the cost of `176` to `480 ms` of loaded bufferbloat. Hysteria2 Brutal kept nearly flat throughput from 0% to 10% loss, `23.8` to `23.2 Mbps` download and `29.3` to `28.7 Mbps` upload, while holding bufferbloat well below BBR.

### Closed-Loop Auto-Tuner Comparison

Single-session scan against a regional Ookla HTTPS server through the VPS using pure payload timing and ACK-corrected upload measurements:

| Profile | Idle Latency | Download Mbps | Download Bloat | Upload Mbps | Upload Bloat |
| --- | ---: | ---: | ---: | ---: | ---: |
| Direct TCP | `134 ms` | `26.2` | `268 ms` | `24.4` | `9 ms` |
| Hysteria2 BBR | `233 ms` | `21.9` | `258 ms` | `41.0` | `520 ms` |
| Hysteria2 Brutal, 45 up / 25 down | `230 ms` | `22.6` | `74 ms` | `42.9` | `43 ms` |

Both download and upload converged cleanly inside two-sided search bounds, cutting upload bufferbloat from `520 ms` under BBR down to `43 ms` while beating both Direct TCP and BBR on upload throughput.

### Why Guessing Brutal Speed Backfires

Overshoot test against Cloudflare with 10 MB x2 downloads, 25 MB background load, and 8 MB x2 uploads:

| Mode | Idle Latency | Loaded Latency | Bufferbloat | Download Run 1 / Run 2 | Upload Run 1 / Run 2 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Direct TCP | `107.2 ms` | `118.0 ms` | `+10.7 ms` | `23.1 / 28.4 Mbps` | `20.8 / 27.2 Mbps` |
| Hysteria2 BBR | `204.5 ms` | `467.5 ms` | `+263.0 ms` | `32.0 / 32.7 Mbps` | `40.2 / 40.5 Mbps` |
| Brutal, 40 / 40 Mbps | `218.7 ms` | `821.3 ms` | `+602.6 ms` | `35.2 / 34.4 Mbps` | `32.7 / 33.0 Mbps` |
| Brutal, 50 / 50 Mbps | `215.4 ms` | `2203.4 ms` | `+1988.0 ms` | `26.4 / 30.4 Mbps` | `31.8 / 40.2 Mbps` |
| Brutal, 60 / 60 Mbps | `221.4 ms` | `1691.6 ms` | `+1470.2 ms` | `33.6 / 28.6 Mbps` | `31.9 / 46.1 Mbps` |

Pushing Brutal past roughly 40 Mbps on that link jumped loaded bufferbloat from `+263.0 ms` to `+1988.0 ms` and reduced download speed.

## Prerequisites

- **Server:** An Ubuntu VPS with a domain A record pointing to its public IP and firewall rules allowing **TCP 80**, **TCP 443**, and **UDP 443**, plus **UDP 20000-50000** if using port hopping.
- **Client:** Python 3.8 or newer and `curl` on Linux, Windows, or macOS, with no third-party Python packages needed.

## Quick Start

### 1. Generate server and client configs

Run from the repository root on Linux, Windows, or macOS:

```bash
python3 client/generate-configs.py --domain "[your-domain]" --email "[your-email]" --port-hop 20000-50000
```

On Windows PowerShell use `python` instead of `python3`. Omit `--port-hop` if you only want standard port 443. Optional flags include `--up 50 --down 50`, `--server-cap 100`, `--masquerade-mode proxy --masquerade-url https://example.com`, `--obfs`, and `--name Hysteria2`.

This writes gitignored `server/.env` and `client/client-local.yaml` files and prints importable `hysteria2://` URIs for both the port-hop profile and a standard port 443 fallback. To print the URIs again later without rotating credentials:

```bash
python3 client/generate-configs.py --print-uri
```

### 2. Provision the Ubuntu VPS

Copy `server/.env` into `server/` on the VPS and run:

```bash
sudo bash server/setup.sh
```

Verify the systemd service and HTTPS masquerade response:

```bash
sudo systemctl status hysteria-server.service
sudo journalctl -u hysteria-server -n 40 --no-pager
curl -I https://[your-domain]
```

To uninstall cleanly, run `sudo bash server/uninstall.sh`, or add `--purge` to also remove the binary and certificates.

### 3. Connect from a client

- **Linux, Windows, or macOS CLI:** Download the official client from [HyNetworks/hysteria releases](https://github.com/HyNetworks/hysteria/releases), place `hysteria` on your `PATH`, and run:
  ```bash
  hysteria client -c client/client-local.yaml
  curl --proxy socks5h://127.0.0.1:10808 https://api.ipify.org
  ```
- **Windows with `v2rayN`:** Copy the `hysteria2://` URI from step 1, press `Ctrl+V` in `v2rayN` to run via its bundled `sing-box` core, set `Up` and `Down` Mbps or leave both at `0` for BBR, then enable `Set system proxy` and `Global` routing.
- **Android with `v2rayNG`, `NekoBox`, or `Hiddify`:** Copy the URI from `--print-uri`, import from clipboard using a recent `2dust/v2rayNG` GitHub release or `NekoBox`, confirm `Port hopping` is `20000-50000` when using the hop profile, and set `Up` and `Down` to `0` for BBR on mobile data or use tuned numbers on fixed Wi-Fi.

### 4. Run the auto-tuner and packet-loss benchmark

Compare Direct TCP, Hysteria2 BBR, and Hysteria2 Brutal on the same target server. The script uses `hysteria` from `PATH`, accepts `--hysteria-bin`, or downloads a temporary upstream binary automatically:

```bash
python3 client/tune-bandwidth.py -c client/client-local.yaml
```

The tuner defaults to dry-run mode. Pass `--apply` to save the winning profile into `client/client-local.yaml`, add `--mode brutal` or `--mode bbr` to force one mode, `--no-direct` to skip the direct baseline, or `--json report.json` to keep per-trial data.

To run the controlled bidirectional packet-loss sweep on Linux using `tc netem` as root:

```bash
sudo python3 client/tune-bandwidth.py -c client/client-local.yaml \
  --netem-iface wlan0 --netem-dir both --netem-loss 0,2,5,10 --netem-delay 0 \
  --brutal-up 30 --brutal-down 25 --json netem-report.json
```

All `tc` qdiscs and the temporary `hy2_ifb0` interface are removed automatically on exit, `SIGINT`, and `SIGTERM`.

## Architecture and Transport Options

```text
+------------------------------+  QUIC / UDP 443 + hop    +-----------------------------------+
| Client: Linux/Win/macOS/App  | -----------------------> | Ubuntu VPS, HyNetworks/hysteria   |
| All Traffic: TCP + UDP       |  Brutal or BBR + TLS1.3  | :443/udp     -> Hysteria2 QUIC    |
| CLI / v2rayN / v2rayNG       |                          | :20k-50k/udp -> :443, optional    |
+------------------------------+                          | :443/tcp     -> HTTPS masquerade  |
                                                          | :80/tcp      -> ACME + redirect   |
                                                          | egress       -> direct internet   |
                                                          +-----------------------------------+
```

- Upstream `HyNetworks/hysteria` handles the QUIC and HTTP/3 proxy, Brutal and BBR congestion control, Let's Encrypt ACME certificates in `/var/lib/hysteria/acme`, and HTTPS masquerade using a static `200 OK` file or an optional reverse proxy.
- `server/setup.sh` sets up the VPS end to end: installs the official binary, tunes kernel sysctl with 16 MB `rmem_max` and `wmem_max` plus `fq` and `bbr`, runs under a non-root `hysteria` user with `CAP_NET_BIND_SERVICE`, and manages idempotent `iptables` port-hopping rules inside systemd.
- **Port Hopping** via `--port-hop 20000-50000` redirects that UDP range to port 443 on the VPS to counter per-port UDP throttling. Clients can connect to port 443 or the hop range concurrently while HTTP/3 `Alt-Svc` masquerade remains intact.
- **Salamander** via `--obfs` obfuscates UDP headers for networks that block QUIC through deep packet inspection. Every client must share the same `OBFS_PASSWORD`, and obfuscation hides QUIC headers so active HTTP/3 probes no longer match `Alt-Svc`.

## Measurement Methodology and Technical Notes

- **Target selection:** Picks the nearest working Ookla `speedtest.net` HTTPS server in the client's region by default via `--target-region client` so the full path from client through VPS back to the local region is measured. Supports `--target-region vps`, `--country`, `--search`, custom `--dl-url` and `--ul-url`, and Cloudflare, Hetzner, or OVH fallbacks.
- **Pure payload throughput:** Computes byte-weighted transfer speed excluding handshake overhead. Download uses `time_total - time_starttransfer`. Upload sends `-H "Expect:"` and subtracts the minimum latency of three 64-byte POST probes to the same `/upload` endpoint from `time_total - time_pretransfer`, cross-checked against a two-size slope check.
- **Two-sided bracketing:** Measures idle propagation latency from the minimum of 5 probes alongside separate download and upload loaded bufferbloat, then brackets both rates around the best throughput-to-bloat score.
- **Bidirectional `tc netem`:** `--netem-dir egress` applies loss only to outbound packets on the root qdisc. `--netem-dir both` mirrors inbound traffic through a temporary `hy2_ifb0` device using `ifb`, `matchall`, and `mirred` so both directions experience the configured loss. Under non-zero loss, transfers that time out or drop below 5 to 6 Mbps automatically fall back to a 2 MB payload so sub-2 Mbps Direct TCP still records accurately instead of timing out.
- **Known limits:** Probes use a single TCP stream with one pass per point, so normal ISP variation across minutes still affects live runs. In the 0% packet-loss row above, residential Wi-Fi fluctuated downward briefly during Direct TCP and BBR download before recovering near 31 / 50 Mbps at 2% to 10%, allowing uncapped BBR to exceed the fixed 30 / 25 Mbps Brutal cap. Also, `tc netem loss` simulates independent random packet loss similar to RF interference rather than queue-driven congestion drops.

## Repository Layout and Tests

| Path | Purpose |
| --- | --- |
| `server/.env.example` | Server config template for domain, ACME email, password, bandwidth caps, and optional `OBFS_PASSWORD` and `PORT_HOP_RANGE` |
| `server/setup.sh` | Ubuntu VPS installer covering official Hysteria2 binary, sysctl tuning, ACME TLS, masquerade, port-hop NAT rules, and systemd |
| `server/uninstall.sh` | Clean removal of systemd unit, sysctl config, port-hop NAT rules, and optional `--purge` for binary and certs |
| `client/client-config.yaml` | Generic Hysteria2 CLI client template exposing SOCKS5 on `:10808` and HTTP on `:10809` |
| `client/generate-configs.py` | Cross-platform generator for `server/.env`, `client/client-local.yaml`, and `hysteria2://` URIs |
| `client/tune-bandwidth.py` | CLI entrypoint for the closed-loop tuner and Layer 4 packet-loss benchmark |
| `client/tuner/` | Modular package split into `config.py`, `probe.py`, `solver.py`, and `cli.py` for YAML lifecycle, HTTP probes, scoring, and `tc netem` control |
| `client/test_tuner.py` | Offline unit tests for config parsing, scoring, bracketing, mode selection, YAML updates, and validators |

Run the offline test suite using Python 3.8+ standard library with no network required:

```bash
python3 -m unittest discover -s client -v
```

## License

Licensed under [MIT](LICENSE). Built on official [HyNetworks/hysteria](https://github.com/HyNetworks/hysteria), downloaded directly from upstream releases without modification.

## Disclaimer

This project is for educational purposes and networking lab study only. Use it only on networks and hosts you own or have permission to access.
