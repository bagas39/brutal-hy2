#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import secrets
import string
import sys
import urllib.parse
from pathlib import Path

ALPHABET = string.ascii_letters + string.digits


def random_secret(length: int = 32) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def clean_domain(val: str) -> str:
    val = val.strip()
    val = re.sub(r"^https?://", "", val, flags=re.I)
    return val.split("/")[0].rstrip("/")


def validate_port_hop(val: str) -> str:
    val = val.strip()
    if not val:
        return ""
    m = re.match(r"^(\d+)-(\d+)$", val)
    if not m:
        raise ValueError(f"invalid --port-hop (expected start-end, e.g. 20000-50000): {val}")
    start, end = int(m.group(1)), int(m.group(2))
    if start < 1024 or end > 65535 or start >= end:
        raise ValueError(f"invalid --port-hop bounds: {val}")
    return f"{start}-{end}"


def parse_env_file(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        vals[k] = v
    return vals


def build_uris(
    domain: str,
    password: str,
    port_hop: str = "",
    obfs_password: str = "",
    name: str = "Hysteria2",
) -> list[tuple[str, str]]:
    base_label = name.strip() or "Hysteria2"
    base_params: list[tuple[str, str]] = [("sni", domain)]
    if obfs_password:
        base_params.append(("obfs", "salamander"))
        base_params.append(("obfs-password", obfs_password))

    uris: list[tuple[str, str]] = []
    if port_hop:
        hop_params = [("sni", domain), ("mport", port_hop)]
        if obfs_password:
            hop_params.append(("obfs", "salamander"))
            hop_params.append(("obfs-password", obfs_password))
        hop_label = urllib.parse.quote(f"{base_label}-PortHop")
        uris.append(("port-hop", f"hysteria2://{password}@{domain}:443/?{urllib.parse.urlencode(hop_params)}#{hop_label}"))
        std_label = urllib.parse.quote(f"{base_label}-443")
        uris.append(("standard :443", f"hysteria2://{password}@{domain}:443/?{urllib.parse.urlencode(base_params)}#{std_label}"))
    else:
        std_label = urllib.parse.quote(base_label)
        uris.append(("standard :443", f"hysteria2://{password}@{domain}:443/?{urllib.parse.urlencode(base_params)}#{std_label}"))
    return uris


def print_uris(uris: list[tuple[str, str]]) -> None:
    print("hysteria2 uri (v2rayN / v2rayNG / NekoBox):")
    for tag, uri in uris:
        if len(uris) > 1:
            print(f"[{tag}]")
        print(uri)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate local Hysteria2 server/.env, client/client-local.yaml, and hysteria2:// URI")
    ap.add_argument("--print-uri", action="store_true", help="Print hysteria2:// URI(s) from existing server/.env without modifying files")
    ap.add_argument("--env-file", default=None, help="Optional path to server .env file for --print-uri")
    ap.add_argument("--domain", default=None, help="VPS domain pointing to server public IP")
    ap.add_argument("--email", default=None, help="ACME email for Let's Encrypt")
    ap.add_argument("--up", type=int, default=50, help="Client upload cap in Mbps (default: 50)")
    ap.add_argument("--down", type=int, default=50, help="Client download cap in Mbps (default: 50)")
    ap.add_argument("--server-cap", type=int, default=100, help="Server bandwidth cap in Mbps (default: 100)")
    ap.add_argument("--masquerade-mode", choices=("file", "proxy"), default="file", help="Masquerade mode (default: file)")
    ap.add_argument("--masquerade-url", default="https://example.com", help="Upstream URL when --masquerade-mode=proxy")
    ap.add_argument("--obfs", action="store_true", help="Enable optional Salamander obfuscation")
    ap.add_argument("--port-hop", default="", help="Optional UDP port-hopping range (e.g. 20000-50000)")
    ap.add_argument("--name", default="Hysteria2", help="Profile label for hysteria2:// URI")
    args = ap.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent
    env_path = Path(args.env_file) if args.env_file else (repo_root / "server" / ".env")

    if args.print_uri:
        if not env_path.is_file():
            print(f"env file not found: {env_path}", file=sys.stderr)
            return 1
        env = parse_env_file(env_path)
        domain = clean_domain(env.get("DOMAIN", ""))
        password = env.get("AUTH_PASSWORD", "").strip()
        obfs_password = env.get("OBFS_PASSWORD", "").strip()
        if not domain or domain == "[your-domain]" or not re.match(r"^[a-zA-Z0-9.-]+$", domain):
            print(f"invalid DOMAIN in {env_path}: {domain}", file=sys.stderr)
            return 1
        if not password or password == "[your-password]":
            print(f"missing AUTH_PASSWORD in {env_path}", file=sys.stderr)
            return 1
        try:
            port_hop = validate_port_hop(env.get("PORT_HOP_RANGE", ""))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print_uris(build_uris(domain, password, port_hop, obfs_password, args.name))
        return 0

    domain = args.domain or input("Server domain (e.g. node.example.com): ")
    domain = clean_domain(domain)
    if not domain or not re.match(r"^[a-zA-Z0-9.-]+$", domain):
        print(f"invalid domain: {domain}", file=sys.stderr)
        return 1

    email = (args.email or input("ACME email (for Let's Encrypt): ")).strip()
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        print(f"invalid email: {email}", file=sys.stderr)
        return 1

    for name, val in (("up", args.up), ("down", args.down), ("server-cap", args.server_cap)):
        if val < 1 or val > 10000:
            print(f"invalid --{name} (1..10000): {val}", file=sys.stderr)
            return 1

    if args.masquerade_mode == "proxy" and not re.match(r"^https://\S+$", args.masquerade_url.strip()):
        print(f"invalid --masquerade-url: {args.masquerade_url}", file=sys.stderr)
        return 1

    try:
        port_hop = validate_port_hop(args.port_hop)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    password = random_secret(32)
    obfs_password = random_secret(24) if args.obfs else ""

    client_path = script_dir / "client-local.yaml"

    # utf8 lf for ubuntu
    env_lines = [
        f"DOMAIN={domain}",
        f"ACME_EMAIL={email}",
        f"AUTH_PASSWORD={password}",
        f"UP_MBPS={args.server_cap}",
        f"DOWN_MBPS={args.server_cap}",
        f"MASQUERADE_MODE={args.masquerade_mode}",
        f"MASQUERADE_URL={args.masquerade_url.strip()}",
        f"OBFS_PASSWORD={obfs_password}",
        f"PORT_HOP_RANGE={port_hop}",
    ]
    with open(env_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(env_lines) + "\n")

    server_addr = f"{domain}:{port_hop}" if port_hop else f"{domain}:443"
    client_lines = [
        f'server: "{server_addr}"',
        f'auth: "{password}"',
        "",
        "tls:",
        f'  sni: "{domain}"',
        "  insecure: false",
    ]
    if obfs_password:
        client_lines += [
            "",
            "obfs:",
            "  type: salamander",
            "  salamander:",
            f'    password: "{obfs_password}"',
        ]
    client_lines += [
        "",
        "bandwidth:",
        f"  up: {args.up} mbps",
        f"  down: {args.down} mbps",
        "",
        "quic:",
        "  keepAlivePeriod: 15s",
        "  maxIdleTimeout: 60s",
        "",
        "socks5:",
        "  listen: 127.0.0.1:10808",
        "",
        "http:",
        "  listen: 127.0.0.1:10809",
    ]
    with open(client_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(client_lines) + "\n")

    print(f"wrote {env_path}")
    print(f"wrote {client_path}")
    print("")
    print_uris(build_uris(domain, password, port_hop, obfs_password, args.name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
