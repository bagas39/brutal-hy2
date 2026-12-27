#!/usr/bin/env python3
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

from tuner import cli, config, probe, solver


def load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, CLIENT_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = load_script("generate_configs", "generate-configs.py")


class TestConfigAndYaml(unittest.TestCase):
    def test_parse_client_yaml_standard_and_obfs(self):
        sample = (
            'server: "node.example.com:20000-50000"\n'
            'auth: "secretpass123456"\n\n'
            "tls:\n"
            '  sni: "node.example.com"\n'
            "  insecure: false\n\n"
            "obfs:\n"
            "  type: salamander\n"
            "  salamander:\n"
            '    password: "obfspassword1234"\n\n'
            "bandwidth:\n"
            "  up: 65 mbps\n"
            "  down: 55 mbps\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "client.yaml"
            p.write_text(sample, encoding="utf-8", newline="\n")
            cfg = config.parse_client_yaml(p)

        self.assertEqual(cfg["server"], "node.example.com:20000-50000")
        self.assertEqual(cfg["host"], "node.example.com")
        self.assertEqual(cfg["sni"], "node.example.com")
        self.assertFalse(cfg["insecure"])
        self.assertEqual(cfg["bw_up"], 65)
        self.assertEqual(cfg["bw_down"], 55)
        self.assertIn("salamander", cfg["obfs_block"])

    def test_parse_client_yaml_ipv6_and_bbr(self):
        sample = (
            'server: "[2001:db8::1]:443"\n'
            'auth: "secretpass123456"\n\n'
            "tls:\n"
            "  insecure: true\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "client.yaml"
            p.write_text(sample, encoding="utf-8", newline="\n")
            cfg = config.parse_client_yaml(p)

        self.assertEqual(cfg["host"], "2001:db8::1")
        self.assertEqual(cfg["sni"], "2001:db8::1")
        self.assertTrue(cfg["insecure"])
        self.assertIsNone(cfg["bw_up"])
        self.assertIsNone(cfg["bw_down"])

    def test_update_yaml_bandwidth_transitions(self):
        template = (CLIENT_DIR / "client-config.yaml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "client.yaml"
            p.write_text(template, encoding="utf-8", newline="\n")

            # brutal to bbr
            config.update_yaml_bandwidth(p, None, None)
            text_bbr = p.read_text(encoding="utf-8")
            self.assertNotIn("bandwidth:", text_bbr)
            self.assertNotIn("\r\n", text_bbr)

            # bbr to brutal
            config.update_yaml_bandwidth(p, 65, 55)
            text_brutal = p.read_text(encoding="utf-8")
            self.assertIn("bandwidth:\n  up: 65 mbps\n  down: 55 mbps\n", text_brutal)
            self.assertLess(text_brutal.index("bandwidth:"), text_brutal.index("quic:"))

            # brutal to updated brutal
            config.update_yaml_bandwidth(p, 45, 30)
            cfg = config.parse_client_yaml(p)
            self.assertEqual(cfg["bw_up"], 45)
            self.assertEqual(cfg["bw_down"], 30)


class TestScoringAndBracketing(unittest.TestCase):
    def test_byte_weighted_mbps(self):
        s1 = {"ok": True, "bytes": 10_000_000, "pure_sec": 2.0}
        s2 = {"ok": True, "bytes": 25_000_000, "pure_sec": 5.0}
        bad = {"ok": False, "bytes": 0, "pure_sec": 0.0}
        self.assertAlmostEqual(probe.byte_weighted_mbps([s1, s2, bad]), 40.0, places=4)
        self.assertEqual(probe.byte_weighted_mbps([bad]), 0.0)

    def test_dir_score_penalties(self):
        self.assertAlmostEqual(solver.dir_score(40.0, 100.0, 700.0), 40.0)
        self.assertAlmostEqual(solver.dir_score(40.0, 600.0, 700.0), 36.0)
        self.assertAlmostEqual(solver.dir_score(40.0, 800.0, 700.0), 26.0)
        self.assertEqual(solver.dir_score(0.0, 10.0, 700.0), 0.0)

    def test_next_dir_target_steps_down_on_bloat(self):
        hist = [(40, 38.0, 900.0, solver.dir_score(38.0, 900.0, 700.0))]
        nxt, done = solver.next_dir_target(hist, 35.0, 200.0, 700.0, 10, 1000)
        self.assertEqual(nxt, 35)
        self.assertFalse(done)

    def test_next_dir_target_steps_up_when_underprovisioned(self):
        hist = [(35, 29.0, 15.0, 29.0)]
        nxt, done = solver.next_dir_target(hist, 35.0, 200.0, 700.0, 10, 1000)
        self.assertEqual(nxt, 40)
        self.assertFalse(done)

    def test_next_dir_target_stops_when_bracketed(self):
        hist = [
            (45, 36.0, 40.0, 36.0),
            (50, 40.0, 45.0, 40.0),
            (55, 37.0, 800.0, 24.05),
        ]
        nxt, done = solver.next_dir_target(hist, 35.0, 200.0, 700.0, 10, 1000)
        self.assertEqual(nxt, 50)
        self.assertTrue(done)
        self.assertTrue(solver.is_bracketed(hist, 10, 1000))

    def test_next_dir_target_respects_hard_cap(self):
        hist = [(45, 42.0, 30.0, 42.0), (50, 46.0, 35.0, 46.0)]
        nxt, done = solver.next_dir_target(hist, 40.0, 150.0, 700.0, 10, 1000, hard_cap=50)
        self.assertEqual(nxt, 50)
        self.assertTrue(done)

    def test_detect_dl_plateau(self):
        flat = [
            (40, 35.0, 30.0, 35.0),
            (45, 35.4, 35.0, 35.4),
            (50, 35.2, 40.0, 35.2),
        ]
        self.assertTrue(solver.detect_dl_plateau(flat))

        bloated = [
            (40, 35.0, 30.0, 35.0),
            (45, 35.4, 150.0, 35.4),
            (50, 35.2, 200.0, 35.2),
        ]
        self.assertFalse(solver.detect_dl_plateau(bloated))

    def test_recommend_mode_decisions(self):
        bbr = {"dl_avg": 30.0, "ul_avg": 40.0, "dl_bloat_ms": 250.0, "ul_bloat_ms": 500.0}

        # lower bloat win
        brutal_low_bloat = {
            "dl_avg": 29.5, "ul_avg": 39.5, "dl_bloat_ms": 70.0, "ul_bloat_ms": 45.0,
            "dl_overshoot": False, "ul_overshoot": False,
        }
        mode, _ = solver.recommend_mode(brutal_low_bloat, bbr, isp_loss_pct=0.0)
        self.assertEqual(mode, "brutal")

        # overshoot falls back
        brutal_overshoot = {
            "dl_avg": 35.0, "ul_avg": 45.0, "dl_bloat_ms": 1200.0, "ul_bloat_ms": 60.0,
            "dl_overshoot": True, "ul_overshoot": False,
        }
        mode, _ = solver.recommend_mode(brutal_overshoot, bbr, isp_loss_pct=0.0)
        self.assertEqual(mode, "bbr")

        # slower prefers bbr
        brutal_slower = {
            "dl_avg": 28.0, "ul_avg": 38.0, "dl_bloat_ms": 240.0, "ul_bloat_ms": 480.0,
            "dl_overshoot": False, "ul_overshoot": False,
        }
        mode, _ = solver.recommend_mode(brutal_slower, bbr, isp_loss_pct=0.0)
        self.assertEqual(mode, "bbr")


class TestHelpers(unittest.TestCase):
    def test_parse_loss_list(self):
        self.assertEqual(cli.parse_loss_list("0, 5, 10.5"), [0.0, 5.0, 10.5])
        with self.assertRaises(ValueError):
            cli.parse_loss_list("")
        with self.assertRaises(ValueError):
            cli.parse_loss_list("60")
        with self.assertRaises(ValueError):
            cli.parse_loss_list("-1")

    def test_build_netem_cmds_egress_and_both(self):
        self.assertEqual(cli.build_netem_cmds("wlan0", 0.0, 0, "egress"), [])
        self.assertEqual(cli.build_netem_cmds("wlan0", 0.0, 0, "both"), [])

        egress = cli.build_netem_cmds("wlan0", 5.0, 10, "egress")
        self.assertEqual(
            egress,
            [["tc", "qdisc", "replace", "dev", "wlan0", "root", "netem", "delay", "10ms", "loss", "5.0%"]],
        )

        both = cli.build_netem_cmds("wlan0", 2.0, 0, "both")
        self.assertEqual(len(both), 6)
        self.assertEqual(both[0], ["tc", "qdisc", "replace", "dev", "wlan0", "root", "netem", "loss", "2.0%"])
        self.assertEqual(both[1], ["ip", "link", "add", cli.NETEM_IFB, "type", "ifb"])
        self.assertIn("matchall", both[4])
        self.assertEqual(both[5], ["tc", "qdisc", "replace", "dev", cli.NETEM_IFB, "root", "netem", "loss", "2.0%"])

        clear_eg = cli.build_clear_netem_cmds("wlan0", "egress")
        self.assertEqual(clear_eg, [["tc", "qdisc", "del", "dev", "wlan0", "root"]])
        clear_both = cli.build_clear_netem_cmds("wlan0", "both")
        self.assertEqual(len(clear_both), 3)
        self.assertEqual(clear_both[2], ["ip", "link", "del", cli.NETEM_IFB])

        with self.assertRaises(ValueError):
            cli.build_netem_cmds("wlan0", 5.0, 0, "ingress")

    def test_measure_profile_loss_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ul_clean = td_path / "ul8.bin"
            ul_load = td_path / "ul16.bin"
            ul_small = td_path / "ul2.bin"
            ul_tiny = td_path / "ul64.bin"
            ul_clean.write_bytes(b"a" * 8_000_000)
            ul_load.write_bytes(b"b" * 16_000_000)
            ul_small.write_bytes(b"c" * 2_000_000)
            ul_tiny.write_bytes(b"0" * 64)

            dl_sizes_seen = []
            ul_sizes_seen = []

            def fake_dl(_curl, _proxy, nbytes, _ep, retries=1, max_time=45):
                dl_sizes_seen.append((nbytes, max_time))
                if nbytes > 2_000_000:
                    return {"ok": False, "http_code": "000", "bytes": 0, "ttfb_ms": None, "total_sec": 0.0, "pure_sec": 0.0, "mbps": 0.0}
                return {"ok": True, "http_code": "200", "bytes": nbytes, "ttfb_ms": 100.0, "total_sec": 10.1, "pure_sec": 10.0, "mbps": 1.6}

            def fake_ul(_curl, _proxy, payload_path, _url, ack_rtt_sec=0.0, retries=1, max_time=50):
                sz = payload_path.stat().st_size
                ul_sizes_seen.append((sz, max_time))
                if sz > 2_000_000:
                    return {"ok": False, "http_code": "000", "bytes": 0, "pretransfer_ms": None, "ack_rtt_ms": 0.0, "total_sec": 0.0, "raw_sec": 0.0, "pure_sec": 0.0, "mbps": 0.0}
                return {"ok": True, "http_code": "200", "bytes": sz, "pretransfer_ms": 50.0, "ack_rtt_ms": 50.0, "total_sec": 8.1, "raw_sec": 8.05, "pure_sec": 8.0, "mbps": 2.0}

            with (
                mock.patch.object(probe, "curl_egress_ip", return_value="198.51.100.1"),
                mock.patch.object(probe, "curl_ttfb", return_value=100.0),
                mock.patch.object(probe, "probe_ul_ack_rtt", return_value=0.05),
                mock.patch.object(probe, "curl_download", side_effect=fake_dl),
                mock.patch.object(probe, "curl_upload", side_effect=fake_ul),
                mock.patch.object(probe, "run_loaded_transfer", side_effect=lambda _c, _p, fn: (fn(), [150.0])),
            ):
                res = probe.measure_profile(
                    "curl", "DIRECT_10%", None, 10_000_000, 25_000_000,
                    ul_clean, ul_load, ul_tiny, ("test", "https://example.com/{nbytes}", False),
                    "https://example.com/up", None,
                    fallback_dl_bytes=2_000_000, fallback_ul_path=ul_small, transfer_timeout=30,
                )

            self.assertEqual(dl_sizes_seen, [(10_000_000, 30), (2_000_000, 90), (2_000_000, 90)])
            self.assertEqual(ul_sizes_seen, [(8_000_000, 30), (2_000_000, 90), (2_000_000, 90)])
            self.assertAlmostEqual(res["dl_avg"], 1.6, places=2)
            self.assertAlmostEqual(res["ul_avg"], 2.0, places=2)
            self.assertIsNone(res["dl_err"])
            self.assertIsNone(res["ul_err"])

    def test_pick_factor_and_jitter(self):
        self.assertEqual(solver.pick_factor({"loss_pct": 0.0, "jitter_ms": 3.0}, {"loss_pct": 0.0}), (1.15, "clean"))
        self.assertEqual(solver.pick_factor({"loss_pct": 2.0, "jitter_ms": 5.0}, {"loss_pct": 0.0}), (1.25, "noisy"))
        self.assertEqual(solver.pick_factor({"loss_pct": 8.0, "jitter_ms": 5.0}, {"loss_pct": 0.0}), (1.10, "high-loss"))
        self.assertIsNone(probe.mean_jitter([10.0]))
        self.assertAlmostEqual(probe.mean_jitter([10.0, 14.0, 12.0]), 3.0)
        self.assertEqual(probe.format_url_host("2001:db8::1"), "[2001:db8::1]")
        self.assertEqual(probe.format_url_host("[2001:db8::1]"), "[2001:db8::1]")
        self.assertEqual(probe.format_url_host("node.example.com"), "node.example.com")

    def test_generate_configs_validators(self):
        self.assertEqual(gen.clean_domain("https://node.example.com/path"), "node.example.com")
        self.assertEqual(gen.validate_port_hop("20000-50000"), "20000-50000")
        self.assertEqual(gen.validate_port_hop(""), "")
        for bad in ("80-443", "50000-20000", "20000-70000", "abc-def"):
            with self.assertRaises(ValueError):
                gen.validate_port_hop(bad)

    def test_build_uris_and_print_uri_mode(self):
        std = gen.build_uris("node.example.com", "secretpass123456")
        self.assertEqual(len(std), 1)
        self.assertIn("sni=node.example.com#Hysteria2", std[0][1])
        self.assertNotIn("mport=", std[0][1])

        hop = gen.build_uris("node.example.com", "secretpass123456", port_hop="20000-50000", obfs_password="obfspassword1234")
        self.assertEqual(len(hop), 2)
        self.assertIn("mport=20000-50000", hop[0][1])
        self.assertIn("obfs=salamander", hop[0][1])
        self.assertNotIn("mport=", hop[1][1])
        self.assertIn("obfs=salamander", hop[1][1])

        env_text = (
            "DOMAIN=node.example.com\n"
            "AUTH_PASSWORD=secretpass123456\n"
            "OBFS_PASSWORD=\n"
            "PORT_HOP_RANGE=20000-50000\n"
        )
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text(env_text, encoding="utf-8", newline="\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = gen.main(["--print-uri", "--env-file", str(env_file)])
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("mport=20000-50000", out)
            self.assertIn("#Hysteria2-PortHop", out)
            self.assertIn("#Hysteria2-443", out)
            self.assertEqual(env_file.read_text(encoding="utf-8"), env_text)


if __name__ == "__main__":
    unittest.main()
