#!/usr/bin/env python3
"""Airport (subscription) SS-node pool sync for the IP-RATE rotator.

Pulls the SS subscription, decodes node URIs, generates one xray outbound per
node (all sharing a single xray process with per-node local SOCKS5 inbounds),
and writes the resulting socks5h:// list into proxies.txt so server.py picks
up the multi-node airport pool as its primary egress.

Design:
  * xray runs ONCE in the WARP container (which holds the shared network ns).
  * Each subscription node -> one local SOCKS5 inbound on 127.0.0.1:10880+i.
  * proxies.txt is rewritten (shared volume, server.py reloads it).
  * WARP remains as fallback if no airport node is usable.
"""
import base64
import concurrent.futures
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

DNS_OVERRIDE = "https://dns.google/resolve?name={host}&type=A"

SUB_URL = os.environ.get(
    "AIRPORT_SUB_URL",
    "https://hetcb.no-mad-sub.one/link/yg6fEqgjKbLDClqw?sub=2",
)
PROXIES_TXT = Path(os.environ.get("PROXY_LIST_FILE", "/app/data/proxies.txt"))
PROXIES_JSON = Path(os.environ.get("XRAY_INBOUNDS_FILE", "/app/data/xray_inbounds.json"))
XRAY_BIN = os.environ.get("XRAY_BIN", "/opt/xray/xray")
XRAY_CONFIG = Path(os.environ.get("XRAY_CONFIG", "/app/data/xray_config.json"))
BASE_PORT = int(os.environ.get("AIRPORT_BASE_PORT", "10880"))
REFRESH_INTERVAL = int(os.environ.get("AIRPORT_REFRESH_INTERVAL", "21600"))
MAX_NODES = int(os.environ.get("AIRPORT_MAX_NODES", "20"))
CHECK_ENDPOINT = os.environ.get("XRAY_CHECK_ENDPOINT", "https://opencode.ai/zen/v1/models")

log = lambda *a: print(f"[airport-sync] {time.strftime('%H:%M:%S')} ", *a, flush=True)


def fetch_subscription() -> bytes:
    # Resolve the subscription host ourselves (override table / DoH), because
    # WARP-source DNS is unready at container start and can be poisoned for
    # the sub domain — plain curl would fail with rc=6. Inject via --resolve.
    p = urllib.parse.urlparse(SUB_URL)
    host = p.hostname or ""
    cmd = ["curl", "-s", "-m", "35", "-A", "clash-verge/1.6"]
    if host:
        ip = resolve_host(host, p.port or 443)
        if ip and ip != host:
            cmd += ["--resolve", f"{host}:{p.port or 443}:{ip}"]
    cmd.append(SUB_URL)
    r = subprocess.run(cmd, capture_output=True, timeout=45)
    if r.returncode != 0:
        raise RuntimeError(f"curl sub failed rc={r.returncode}: {r.stderr[:200]}")
    return r.stdout


def decode_subscription(raw: bytes) -> list:
    """Decode base64 subscription into a list of node URI strings."""
    text = raw.decode("utf-8", errors="ignore").strip()
    # Sometimes the whole payload is base64; sometimes already plaintext.
    candidates = [text]
    try:
        padded = text + "=" * (-len(text) % 4)
        candidates.append(base64.b64decode(padded).decode("utf-8", errors="ignore"))
    except Exception:
        pass
    nodes = []
    seen = set()
    for cand in candidates:
        for line in cand.splitlines():
            line = line.strip()
            if not line or line in seen:
                continue
            if line.startswith(("ss://", "vmess://", "trojan://")):
                seen.add(line)
                nodes.append(line)
        if nodes:
            break
    return nodes


def _load_gtm_overrides() -> dict:
    """Load the GTM->real-IP override table (data/gtm_overrides.json, written
    by the host resolver because WARP-source DoH gets poisoned). Returns
    {gtm_domain: [ip,...]}."""
    path = Path(os.environ.get("GTM_OVERRIDES_FILE", "/app/data/gtm_overrides.json"))
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return {k: v for k, v in data.items() if isinstance(v, list) and not k.startswith("_")}
    except Exception as e:
        log("gtm overrides load error: %s", e)
    return {}


def resolve_host(host: str, port: Optional[int] = None) -> str:
    """Resolve a node hostname to a TCP-reachable IP.

    1. Ask DoH for the CNAME target (gtm-<region>.v51124.qpon).
    2. If that GTM domain has a real-IP override (host-resolved table), probe
       each override IP for TCP reachability on the node port and pick the
       first one that connects. WARP-source DoH A-records are poisoned
       (127.127.127.5 / 36.141.40.13), so overrides are the reliable path.
    3. Otherwise fall back to DoH A records (probe), then system DNS.
    Returns an IP, or the original host as last resort."""
    gtm_ips = _gtm_override_ips(host)
    if gtm_ips:
        for ip in gtm_ips:
            if _tcp_reachable(ip, port):
                log("node %s -> override IP %s (port %s)", host.split(".")[0][-10:], ip, port)
                return ip
        log("node %s override IPs all unreachable on port %s; falling back", host.split(".")[0][-10:], port)
    ips = _parse_doh_all(DNS_OVERRIDE.format(host=host))
    if not ips:
        ips = _parse_doh_all("https://1.1.1.1/dns-query?name={host}&type=A".format(host=host))
    for ip in ips:
        if port and _tcp_reachable(ip, port):
            return ip
        if not port:
            return ip
    if ips:
        return ips[0]
    try:
        return socket.gethostbyname(host)
    except Exception:
        return host


def _gtm_override_ips(host: str) -> list:
    """Return the override IP list for a node host's GTM target, if known."""
    cname = _doh_cname(host)
    if not cname:
        return []
    return _load_gtm_overrides().get(cname, [])


def _doh_cname(host: str) -> Optional[str]:
    """Ask DoH for the CNAME target of a node host (e.g. gtm-hk.v51124.qpon)."""
    try:
        req = urllib.request.Request(DNS_OVERRIDE.format(host=host), headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        for ans in data.get("Answer", []):
            if ans.get("type") == 5:
                return ans["data"].rstrip(".")
    except Exception:
        pass
    return None


def _tcp_reachable(ip: str, port: int, timeout: float = 5.0) -> bool:
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


def _parse_doh_all(url: str) -> list:
    """Parse a DoH JSON response into a list of A-record IPs (following CNAMEs)."""
    out = []
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        for ans in data.get("Answer", []):
            if ans.get("type") == 1 and re.match(r"^\d+\.\d+\.\d+\.\d+$", ans.get("data", "")):
                out.append(ans["data"])
            elif ans.get("type") == 5:
                out.extend(_parse_doh_all(DNS_OVERRIDE.format(host=ans["data"].rstrip("."))))
    except Exception:
        pass
    return out


def parse_ss(uri: str) -> dict:
    """Parse an ss:// URI into {'server','port','method','password'}."""
    p = urllib.parse.urlparse(uri)
    host = p.hostname
    port = p.port
    userinfo = p.username or ""
    pw = p.password or ""
    if userinfo and not pw:
        # ss://base64(method:password)@host:port
        try:
            dec = base64.b64decode(userinfo + "=" * (-len(userinfo) % 4)).decode()
            method, pw = dec.split(":", 1)
        except Exception:
            method, pw = "aes-256-gcm", ""
    else:
        method = userinfo
    return {"server": host, "port": port, "method": method, "password": pw}


def _parse_and_resolve(uri: str):
    """Parse a node URI and resolve its host to a reachable IP. Runs in the
    thread pool."""

    def _resolve(host, port_):
        try:
            return resolve_host(host, port_)
        except Exception as e:
            raise ValueError(f"resolve {host}: {e}")

    if uri.startswith("ss://"):
        nd = parse_ss(uri)
        return "shadowsocks", {"address": _resolve(nd["server"], nd["port"]), "port": nd["port"], "method": nd["method"], "password": nd["password"]}
    if uri.startswith("vmess://"):
        b64 = uri[8:]
        cfg = json.loads(base64.b64decode(b64 + "=" * (-len(b64) % 4)))
        protocol = "vmess"
        vport = int(cfg.get("port"))
        settings = {"vnext": [{"address": _resolve(cfg.get("add"), vport), "port": vport, "users": [{"id": cfg.get("id"), "alterId": int(cfg.get("aid") or 0)}]} ]}
        return protocol, settings
    raise ValueError("unsupported protocol")


def build_xray_config(nodes: list) -> dict:
    """Build a single xray config: N local SOCKS5 inbounds + N SS outbounds.

    Node parsing + GTM-override resolution are done in PARALLEL (8 workers) so
    the first usable node is ready in seconds instead of a minute."""
    inbounds, outbounds = [], []
    entries = []  # (tag, local_port, uri_display)
    parsed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {}
        for i, uri in enumerate(nodes[:MAX_NODES]):
            futures[pool.submit(_parse_and_resolve, uri)] = i
        for fut in concurrent.futures.as_completed(futures):
            i = futures[fut]
            try:
                protocol, settings = fut.result()
                parsed.append((i, protocol, settings, nodes[i][:80]))
            except Exception as e:
                log("skip node %d: %s", i, e)
    parsed.sort(key=lambda x: x[0])
    for i, protocol, settings, uri in parsed:
        port = BASE_PORT + i
        inbounds.append({
            "tag": f"in{i}",
            "listen": "127.0.0.1",
            "port": port,
            "protocol": "socks",
            "settings": {"udp": False, "auth": "noauth"},
            "streamSettings": {"network": "tcp"},
        })
        outbounds.append({
            "tag": f"out{i}",
            "protocol": protocol,
            "settings": settings,
        })
        entries.append({"tag": f"out{i}", "port": port, "uri": uri})
    outbounds.append({"tag": "direct", "protocol": "freedom"})
    # Route: every local inbound -> its own tagged outbound; anything else direct.
    routing_rules = []
    for e in entries:
        routing_rules.append({
            "type": "field",
            "inboundTag": [f"in{e['tag'][3:]}"],
            "outboundTag": e["tag"],
        })
    return {
        "log": {"loglevel": "warning"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "routing": {"rules": routing_rules, "strategy": "rules"},
    }


def write_proxies_txt(entries: list, preserve_residential: bool = True):
    """Rewrite proxies.txt with socks5h://127.0.0.1:port lines for each node.

    Residential (Webshare) lines injected via PROXY_LIST env are NOT written
    here — they live in the environment and server.py merges them. But if the
    file currently holds residential lines (legacy), preserve them so the
    airport rewrite never silently drops the paid residential proxy.
    """
    preserved = []
    if preserve_residential and PROXIES_TXT.exists():
        for line in PROXIES_TXT.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "webshare" in line.lower() or "residential" in line.lower():
                preserved.append(line)
    lines = ["# Auto-generated by airport-sync. Do not edit.", "# Each line = one airport SS node via local xray SOCKS5."]
    for e in entries:
        lines.append(f"socks5h://127.0.0.1:{e['port']}")
    lines.extend(preserved)
    PROXIES_TXT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log("wrote %d airport nodes (+%d preserved residential) to %s", len(entries), len(preserved), PROXIES_TXT)


def probe_nodes(entries, config_path) -> list:
    """Probe all inbounds in PARALLEL (12 workers). Returns entries that
    reach the check endpoint. Writes proxies.txt incrementally: as soon as the
    FIRST usable node is found it is written (proxy server hot-reloads within
    5s and starts using it), then the final write includes the full pool."""
    good = []

    def _probe(e):
        cmd = ["curl", "-s", "-m", "10", "-x", f"socks5h://127.0.0.1:{e['port']}", "-o", "/dev/null", "-w", "%{http_code}", CHECK_ENDPOINT]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout.strip()
            return e, out.startswith("200"), out
        except Exception as ex:
            return e, False, type(ex).__name__

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_probe, e) for e in entries]
        for fut in concurrent.futures.as_completed(futures):
            e, ok, note = fut.result()
            if ok:
                good.append(e)
                if len(good) == 1:
                    log("first usable node=%s port=%s -> writing partial pool", e["tag"], e["port"])
                    write_proxies_txt(good)
            else:
                log("node %s probe HTTP=%s (skip)", e["tag"], note)
    if good:
        write_proxies_txt(good)
    else:
        log("no usable nodes after probe")
    return good


def restart_xray(config: dict, config_path: Path, pidfile: Path) -> None:
    config_path.write_text(json.dumps(config, indent=1), encoding="utf-8")
    if pidfile.exists():
        try:
            pid = int(pidfile.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            time.sleep(1)
        except Exception:
            pass
    with open(pidfile, "w") as f:
        proc = subprocess.Popen(
            [XRAY_BIN, "-c", str(config_path)],
            stdout=open("/tmp/xray.log", "a"),
            stderr=subprocess.STDOUT,
        )
        f.write(str(proc.pid))
    log("xray restarted pid=%d with %d inbounds", proc.pid, len(config["inbounds"]))


def main():
    pidfile = Path("/tmp/xray.pid")
    log("airport pool sync started (sub=%s)", SUB_URL.split("/link/")[-1])
    while True:
        try:
            raw = fetch_subscription()
            nodes = decode_subscription(raw)
            log("fetched subscription: %d nodes", len(nodes))
            if not nodes:
                log("no nodes decoded; waiting")
                time.sleep(60)
                continue
            config = build_xray_config(nodes)
            if not config["inbounds"]:
                log("no usable inbounds; waiting")
                time.sleep(120)
                continue
            restart_xray(config, XRAY_CONFIG, pidfile)
            time.sleep(3)
            entries = [
                {"tag": cfg["tag"], "port": cfg["port"]}
                for cfg in config["inbounds"]
            ]
            good = probe_nodes(entries, XRAY_CONFIG)
            log("probe: %d/%d usable", len(good), len(entries))
        except Exception as e:
            log("sync error: %s (retry in 60s)", e)
            time.sleep(60)
            continue
        time.sleep(REFRESH_INTERVAL)


if __name__ == "__main__":
    main()