"""Unit tests for the airport-pool egress selection (server.py changes).

Verifies (no network):
  * load_proxy_list merges proxies.txt airport nodes + env residential.
  * _pick_airport_proxy round-robins across xray-source nodes.
  * force_advance_outbound_proxy advances within the airport pool.
  * proxies.txt mtime-based hot reload is wired (no crash on missing file).
"""
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp()
PROXY_FILE = Path(_TMP) / "proxies.txt"
os.environ["PROXY_LIST_FILE"] = str(PROXY_FILE)
os.environ["PROXY_LIST"] = "socks5h://user:pass@residential.example.com:1080"
os.environ["AFFINITY_DB_PATH"] = os.path.join(_TMP, "affinity.db")

import server  # noqa: E402


def _write_proxies(lines):
    PROXY_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_load_merges_airport_and_residential():
    _write_proxies([
        "# header",
        "socks5h://127.0.0.1:10880",
        "socks5h://127.0.0.1:10881",
    ])
    server.load_proxy_list()
    nodes = server._proxy_nodes
    urls = sorted(n.url for n in nodes)
    assert "socks5h://127.0.0.1:10880" in urls
    assert "socks5h://127.0.0.1:10881" in urls
    assert any("residential.example.com" in n.url for n in nodes)
    assert len(nodes) == 3


def test_pick_airport_proxy_round_robin():
    _write_proxies([
        "socks5h://127.0.0.1:10880",
        "socks5h://127.0.0.1:10881",
        "socks5h://127.0.0.1:10882",
    ])
    server.load_proxy_list()
    server.pinned_index = None
    picks = {server._pick_airport_proxy()["https"] for _ in range(6)}
    # 3 distinct nodes seen (round-robin over 3 in 6 calls)
    assert len(picks) == 3
    assert all("127.0.0.1" in u for u in picks)


def test_pick_airport_proxy_returns_none_when_only_residential():
    os.environ["PROXY_LIST"] = "socks5h://user:pass@residential.example.com:1080"
    _write_proxies([""])  # empty airport file -> no xray nodes
    server.load_proxy_list()
    server.pinned_index = None
    assert server._pick_airport_proxy() is None


def test_force_advance_rotates_airport_only():
    _write_proxies([
        "socks5h://127.0.0.1:10880",
        "socks5h://127.0.0.1:10881",
    ])
    server.load_proxy_list()
    server.pinned_index = None
    server._proxy_index = 0
    server.force_advance_outbound_proxy()
    assert server._proxy_index == 1
    server.force_advance_outbound_proxy()
    assert server._proxy_index == 0  # wraps within 2-node airport pool


def test_hot_reload_detects_file_change():
    _write_proxies(["socks5h://127.0.0.1:10880"])
    server.load_proxy_list()
    assert len(server._proxy_nodes) == 2  # airport + residential

    _write_proxies(["socks5h://127.0.0.1:10880", "socks5h://127.0.0.1:10881"])
    server.load_proxy_list()  # simulates the reload loop firing
    urls = [n.url for n in server._proxy_nodes]
    assert "socks5h://127.0.0.1:10881" in urls
    assert len(server._proxy_nodes) == 3


def test_pinned_airport_node_returns_fixed():
    _write_proxies([
        "socks5h://127.0.0.1:10880",
        "socks5h://127.0.0.1:10881",
    ])
    server.load_proxy_list()
    server.pinned_index = 0
    for _ in range(4):
        assert server._pick_airport_proxy()["https"] == "socks5h://127.0.0.1:10880"
    server.pinned_index = None