import asyncio
import json
import logging
import os
import random
import signal
import sqlite3
import threading
import time
import uuid
import hashlib
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import AsyncGenerator, Dict, List, Optional, Tuple, Set
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

import uvicorn
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from prometheus_client import Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST

from curl_cffi import requests as cffi_requests
from rate_limits import classify_upstream_429
from rotator import flow_lock, active_flows_count, get_public_ip, get_ip_location, rotation_count

# Affinity-domain taint / Direct-IP quarantine / recovery state machine.
# See affinity_state.py and the redesign prompt (RULE A/B, Sections 2-26).
import affinity_state as aff

affinity_quarantine = aff.DirectIPQuarantine()
# P1-5 (GPT review): recovery ledger persisted to SQLite so recovery budgets /
# epochs / taint survive container restarts (same affinity.db as quarantine).
affinity_registry = aff.AffinityRegistry(db_path=aff.AFFINITY_DB_PATH)
affinity_recovery = None  # built in init_affinity() once rotate_egress exists

# Residential spend meter (Section 23): hard budget for the paid pool.
residential_meter = aff.ResidentialMeter()

# Content rewrite strategy used during direct affinity recovery (Section 11/12).
# compress_context preserves semantics; drop_history is lossy and NOT default.
AFFINITY_REWRITE_STRATEGY = os.environ.get("AFFINITY_REWRITE_STRATEGY", "compress_context")

# Per-process client/transport instance generation counter (Section 3.3 / 14).
_client_instance_gen = {"value": 0}
_client_instance_lock = threading.Lock()


def _next_client_instance_generation() -> int:
    with _client_instance_lock:
        _client_instance_gen["value"] += 1
        return _client_instance_gen["value"]


def capture_egress_snapshot(force_residential_request: bool, conv_id: str) -> aff.EgressSnapshot:
    """P0-2: freeze the egress identity AT THE MOMENT the outbound request is
    built. Response handling must use this snapshot, never a later egress-cache
    read. IP is best-effort (cache may lag); generation/epochs are authoritative."""
    try:
        st = affinity_registry.get(conv_id)
    except Exception:
        st = None
    epoch = st.upstream_affinity_epoch if st else 0
    content = st.content_generation if st else 0
    client = st.client_instance_generation if st else 0
    return aff.EgressSnapshot(
        ip=get_cached_egress().get("ip"),
        egress_generation=egress_generation,
        affinity_epoch=epoch,
        client_instance_generation=client,
        content_generation=content,
        route="residential" if force_residential_request else "direct",
    )


def _confirm_direct_ip_success(snapshot: aff.EgressSnapshot) -> None:
    """C3 (P0-2 fixed): promote CANDIDATE -> HEALTHY using the request's OWN
    frozen snapshot, never the egress cache at response time (avoids TOCTOU:
    a gen-N success must not promote gen-N+1's candidate)."""
    try:
        if snapshot.route != "direct" or not snapshot.ip:
            return
        affinity_quarantine.confirm_business_success(snapshot.ip)
    except Exception as exc:
        log.debug("confirm_business_success skipped: %s", exc)


def run_direct_ip_probe(ip_hint: Optional[str] = None, timeout: float = 8.0) -> Tuple[bool, bool, Optional[int]]:
    """Section 20: low-cost, bounded, business-path probe through the Direct
    egress. Returns (transport_ok, business_ok, http_status).

    transport_ok alone does NOT count as recovery -- the business path (upstream
    models endpoint) must return 2xx; a 429/5xx keeps the IP unrecovered."""
    try:
        _resolve_session_type()
        sess = SessionType(**_session_kwargs())
        try:
            r = sess.get(
                f"{TARGET_ZEN_BASE}/models",
                impersonate="chrome124",
                timeout=timeout,
                headers={"Authorization": "Bearer public",
                         "User-Agent": "OpenCode-IP-Rotator/1.0"},
            )
            if r.status_code == 200:
                return True, True, r.status_code
            return True, False, r.status_code
        finally:
            try:
                sess.close()
            except Exception:
                pass
    except Exception:
        return False, False, None


def _recovery_rotate_warp(remaining: Optional[float] = None) -> Optional[str]:
    """Recovery-engine adapter: rotate the real Direct (WARP) egress and return
    the verified NEW public IP, or None if rotation failed.

    The engine rejects the result unless the IP actually changed and is not
    already quarantined (Section 9, B). `remaining` (seconds) caps the WARP
    rotator request so a slow rotation cannot overrun the recovery deadline."""
    try:
        if remaining is not None:
            timeout = min(35, max(5.0, remaining))
        else:
            timeout = 35
        success, ip = rotate_egress("direct-affinity-recovery")
        return ip if success else None
    except Exception as exc:
        log.warning("recovery rotate_warp failed: %s", exc)
        return None


def _rotate_residential_ip() -> Optional[str]:
    """Residential recovery adapter: force a fresh rotating-residential
    connection and return its egress IP, or None if unavailable."""
    residential = [n for n in _proxy_nodes if n.source == "residential"]
    if not residential:
        residential_meter.record_probe(failed=True)
        return None
    rp = {"http": residential[0].url, "https": residential[0].url}
    ip = verify_ip_via_proxy(rp)
    residential_meter.record_probe(failed=ip is None)
    return ip


def init_affinity() -> None:
    global affinity_recovery
    affinity_recovery = aff.DirectAffinityRecovery(
        quarantine=affinity_quarantine,
        registry=affinity_registry,
        rotate_fn=_recovery_rotate_warp,
        get_egress_ip_fn=get_public_ip,
        current_egress_generation_fn=lambda: egress_generation,
        bump_egress_generation_fn=bump_egress_generation,
        new_client_session_fn=_next_client_instance_generation,
        probe_fn=lambda ip: run_direct_ip_probe(ip)[1],
    )


# P1-4: async singleflight wrapper. The engine's threading.Event waiter is fine
# for unit tests, but under a 429 storm each waiting FastAPI request would block
# an executor thread. Here only the OWNER occupies a to_thread worker; waiters
# await an asyncio.Future and do not consume threads.
_recovery_futures: Dict[int, asyncio.Future] = {}
_recovery_futures_lock = threading.Lock()


async def run_direct_recovery_async(snapshot: aff.EgressSnapshot, conv_id: str,
                                    id_source: Optional[str], headers: dict):
    if affinity_recovery is None:
        return None
    gen = snapshot.egress_generation
    with _recovery_futures_lock:
        fut = _recovery_futures.get(gen)
        if fut is None:
            fut = asyncio.get_event_loop().create_future()
            _recovery_futures[gen] = fut
            is_owner = True
        else:
            is_owner = False
    if not is_owner:
        return await fut
    try:
        result = await asyncio.to_thread(
            affinity_recovery.coordinate, conv_id, snapshot, id_source, headers)
        fut.set_result(result)
    except Exception as exc:
        if not fut.done():
            fut.set_exception(exc)
        result = None
    finally:
        with _recovery_futures_lock:
            _recovery_futures.pop(gen, None)
    return result


# Recovery decision for an upstream 429 (replaces the old direct<->residential
# ping-pong). Returns one of the actions below.
RECOVERY_GIVEUP = "giveup"
RECOVERY_RESIDENTIAL = "residential"
RECOVERY_DIRECT = "direct"
RECOVERY_ADVANCE = "advance"


class EgressPolicyViolation(RuntimeError):
    pass


def _assert_egress_policy(force_residential_request: bool, proxies: Optional[dict]) -> None:
    """RULE A production guard (GPT review): a RESIDENTIAL_ONLY request must
    never be sent through the Direct egress, no matter which retry/recovery
    branch we are in. Immutable policy is frozen at request start; this guard
    makes violations loud instead of silent."""
    if force_residential_request and proxies is None:
        raise EgressPolicyViolation("RULE A violated: residential-only request routed to direct")


def decide_429_recovery(response, model_name: str, attempt: int,
                        force_residential_request: bool,
                        logical_session_id: str, id_source: Optional[str],
                        headers: dict) -> Tuple[str, float]:
    """Classify an upstream 429 and decide the recovery action.

    RULE A / RULE B / Section 17:
      * quota class -> give up (account/plan limit, IP rotation cannot help).
      * Direct 429  -> DIRECT affinity recovery (rotate WARP + epoch reset +
                       content rewrite). NEVER fall back to residential.
      * NEW_SESSION residential 429 -> RESIDENTIAL recovery only. NEVER fall
                       back to direct.
    """
    category, retry_seconds, _ = classify_upstream_429(response)
    outbound_ip = get_cached_egress().get("ip")
    if category == "quota":
        # Quota is per-egress-IP: the airport pool gives us many distinct IPs,
        # so advance to the next node (new IP = fresh quota) instead of giving
        # up. Only give up once every node has been tried (attempt >= max).
        if not force_residential_request and attempt < MAX_RETRIES_ON_429:
            log.warning(
                "Upstream quota 429 for '%s' (DIRECT/airport attempt %s/%s) -> advance to next airport node",
                model_name, attempt, MAX_RETRIES_ON_429,
            )
            log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
            return RECOVERY_ADVANCE, 0.0
        signal_rate_limit_exhausted(model_name, category, retry_seconds)
        log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
        return RECOVERY_GIVEUP, 0.0
    if attempt < MAX_RETRIES_ON_429:
        delay = min(retry_seconds if retry_seconds is not None else 10.0, 60.0)
        if force_residential_request:
            log.warning(
                "Upstream %s for '%s' (NEW_SESSION residential, attempt %s/%s) -> residential recovery only",
                category, model_name, attempt, MAX_RETRIES_ON_429,
            )
            log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
            return RECOVERY_RESIDENTIAL, delay
        log.warning(
            "Upstream %s for '%s' (DIRECT attempt %s/%s) -> direct affinity recovery (epoch reset)",
            category, model_name, attempt, MAX_RETRIES_ON_429,
        )
        log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
        return RECOVERY_DIRECT, delay
    signal_rate_limit_exhausted(model_name, category, retry_seconds)
    log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
    return RECOVERY_GIVEUP, 0.0

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------
IP_HISTORY_LIMIT = 20
PAGE_SIZE = 5
BACKOFF_CAP = 30
POLL_ATTEMPTS = 6
WARP_ROTATION_ATTEMPTS = 4
WARP_POST_ROTATION_SLEEP = 3
DEFAULT_PROMPT_TOKENS = 50
DEFAULT_COMPLETION_TOKENS = 100
STREAM_CHUNK_SIZE = 4096
MODEL_DISCOVERY_INTERVAL = 300
DASHBOARD_REFRESH_INTERVAL = 3
STARTUP_TIME = time.time()
ENABLE_HTTP2 = os.environ.get("ENABLE_HTTP2", "false").lower() in ("true", "1", "yes")
STREAM_TIMEOUT = 600
FLOW_LEASE_TTL_SECONDS = int(os.environ.get("FLOW_LEASE_TTL_SECONDS", "90"))
FLOW_LEASE_HEARTBEAT_SECONDS = int(os.environ.get("FLOW_LEASE_HEARTBEAT_SECONDS", "15"))

# -----------------------------------------------------------------------------
# JSON Structured Logging
# -----------------------------------------------------------------------------
class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": self.formatTime(record, self.datefmt or "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry)

# -----------------------------------------------------------------------------
# Proxy Pool / Custom Proxy List Support (health-aware)
# -----------------------------------------------------------------------------
PROXY_FILE = Path(os.environ.get("PROXY_LIST_FILE", "/app/data/proxies.txt"))
PROXY_ROTATION_INTERVAL = int(os.environ.get("PROXY_ROTATION_INTERVAL", "300"))
PROBE_INTERVAL = int(os.environ.get("PROBE_INTERVAL", "60"))
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "3"))
PROBE_CONCURRENCY = int(os.environ.get("PROBE_CONCURRENCY", "10"))
SCORE_DECAY_FAIL = 15
SCORE_DECAY_SUCCESS = 2
LOW_SCORE_THRESHOLD = 30
MEDIUM_SCORE_THRESHOLD = 70
CONSECUTIVE_FAIL_LIMIT = 3


class ProxyNode:
    """A proxy with accumulated health metrics.

    A single check failure never kills a node; trust decays with every
    additional failure (score -15) and recovers on success (+2). Nodes below
    LOW_SCORE_THRESHOLD are excluded from rotation until they recover.
    """
    __slots__ = ("url", "score", "fail_count", "success_count",
                 "consecutive_fails", "last_check", "last_success_at", "source", "egress_ip")

    def __init__(self, url: str, source: str = "xray"):
        self.url = url
        self.score = 100
        self.fail_count = 0
        self.success_count = 0
        self.consecutive_fails = 0
        self.last_check = 0.0
        self.last_success_at = None
        self.source = source
        self.egress_ip = None


_proxy_nodes: List[ProxyNode] = []
_proxy_index = 0
_proxy_window_start = 0.0
_proxy_lock = threading.Lock()
_probe_stop = threading.Event()
_proxy_reload_stop = threading.Event()

# xray -> residential escalation: after this many consecutive xray request
# failures, one attempt is routed through the paid residential proxy (which
# auto-rotates IPs), then the streak resets so the next failure starts again
# from the next xray node. Driven only by real request outcomes, not the
# health probe.
_xray_fail_streak = 0
XRAY_FAIL_THRESHOLD = 2

# A residential attempt during escalation is a cheap fallback: the request has
# already failed on 2 xray nodes, so a failed residential try is no worse than a
# 3rd xray retry. The paid proxy's score oscillates from rotating-pool blips, so
# only require a minimal trust floor (a fully dead node, score 0, is skipped).
RES_ESCALATION_MIN_SCORE = 10

# Manual egress mode override: "auto" (xray + residential escalation),
# "xray" (xray only, no escalation), "residential" (force residential).
# Default is residential: the user removed the airport node pool (proxies.txt
# is empty) and wants all traffic through the paid residential proxy only.
egress_mode = "residential"
_egress_mode_lock = threading.Lock()
# Count of actual proxy rotations performed (manual rotate / advance).
proxy_rotation_count = 0
_proxy_rotation_lock = threading.Lock()
# Manually pinned node index (direct switch). None = follow mode/round-robin.
pinned_index = None
# Static node mode: if True, ALL requests use pinned_index (no rotation, for
# unstable airport nodes). Can enable via /api/egress/static endpoint.
static_node_mode = False
# Smart residential mode: use residential proxy for new conversations & subagents
# to break through potential IP blacklists, then switch to xray pool to save bandwidth.
RESIDENTIAL_FOR_NEW_CONVERSATION = os.environ.get("RESIDENTIAL_FOR_NEW_CONVERSATION", "false").lower() == "true"
RESIDENTIAL_FOR_SUBAGENT = os.environ.get("RESIDENTIAL_FOR_SUBAGENT", "false").lower() == "true"

# Conversation tracking for dashboard statistics
_conversation_tracker: Dict[str, dict] = {}  # {conv_id: ConversationInfo}
_conversation_tracker_lock = threading.Lock()

# 429 recovery: forge new conversation to bypass rate limits
FORGE_NEW_ON_429 = os.environ.get("FORGE_NEW_ON_429", "false").lower() == "true"
FORGE_STRATEGY = os.environ.get("FORGE_STRATEGY", "drop_history")  # drop_history / compress_context
_rate_limited_conversations: Set[str] = set()  # Conversations that hit 429


def _content_to_text(content) -> str:
    """Normalize message content to plain text.
    OpenCode may send content as str OR as a list of parts
    (e.g. [{"type":"text","text":"..."}]). Never crash on either."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("text") or item.get("content") or ""
                if t:
                    parts.append(str(t))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def extract_conversation_id(headers: dict, payload: dict) -> str:
    """Extract or generate conversation ID for tracking."""
    # OpenCode Desktop sends a stable x-opencode-session header per
    # conversation — the most reliable identifier.
    sid = _extract_session_id(headers)
    if sid:
        return sid
    # Try x-opencode-conversation-id header
    for k, v in headers.items():
        if "conversation" in k.lower() and "id" in k.lower():
            return v
    # Fallback: generate from first user message hash
    messages = payload.get("messages", [])
    if messages:
        first_user = next((m for m in messages if m.get("role") == "user"), None)
        if first_user:
            content_hash = hashlib.md5(_content_to_text(first_user.get("content", "")).encode(errors="ignore")).hexdigest()[:12]
            return f"conv-{content_hash}"
    # Last resort: random ID
    return f"conv-{uuid.uuid4().hex[:8]}"


def get_conversation_name(payload: dict) -> str:
    """Extract human-readable name from first user message."""
    messages = payload.get("messages", [])
    first_user = next((m for m in messages if m.get("role") == "user"), None)
    if first_user:
        content = _content_to_text(first_user.get("content", ""))[:30]
        return content + ("..." if len(_content_to_text(first_user.get("content", ""))) > 30 else "")
    return "Unnamed conversation"


def track_conversation_request(conv_id: str, name: str, ip: str, tokens: dict, status: str = "active"):
    """Track conversation request for dashboard statistics."""
    with _conversation_tracker_lock:
        if conv_id not in _conversation_tracker:
            _conversation_tracker[conv_id] = {
                "id": conv_id,
                "name": name,
                "first_ip": ip,
                "used_ips": [],
                "request_count": 0,
                "total_tokens": {"prompt": 0, "completion": 0},
                "last_seen": time.time(),
                "status": status,
            }
        conv = _conversation_tracker[conv_id]
        if ip and ip not in conv["used_ips"]:
            conv["used_ips"].append(ip)
        conv["request_count"] += 1
        conv["total_tokens"]["prompt"] += tokens.get("prompt", 0)
        conv["total_tokens"]["completion"] += tokens.get("completion", 0)
        conv["last_seen"] = time.time()
        if status == "rate_limited":
            conv["status"] = "rate_limited"
            _rate_limited_conversations.add(conv_id)


def forge_new_conversation(payload: dict, strategy: str) -> dict:
    """Forge payload to disguise as new conversation after 429.
    - drop_history: Keep only last user message (lose context)
    - compress_context: Compress history into system prompt (preserve semantics)
    """
    messages = payload.get("messages", [])
    if strategy == "drop_history":
        # Keep only last user message
        last_user = [m for m in messages if m.get("role") == "user"]
        if last_user:
            payload["messages"] = [last_user[-1]]
    elif strategy == "compress_context":
        # Compress history into system prompt
        history_text = "\n".join([f"{m.get('role','?')}: {m.get('content','')}" for m in messages[:-1]])
        last_user = [m for m in messages if m.get("role") == "user"]
        if last_user and history_text:
            compressed_system = {
                "role": "system",
                "content": f"Previous context:\n{history_text}\n\nContinue the discussion:"
            }
            payload["messages"] = [compressed_system, last_user[-1]]
    return payload


# Sessions that already spent their residential "conversation opening" request.
# OpenCode Desktop sends a stable x-opencode-session header per conversation;
# ONLY the first request of a session may use residential, every later request
# of the same session goes direct (regardless of message count — sub-requests
# like title generation / tool turns also carry short message lists).
_residential_seen_sessions: Set[str] = set()
_residential_seen_lock = threading.Lock()


def _extract_session_id(headers: dict) -> Optional[str]:
    """Return the OpenCode session identifier, if the client sent one."""
    for k, v in headers.items():
        kl = k.lower()
        if kl == "x-opencode-session" and v:
            return v
    return None


def should_force_residential(headers: dict, payload: dict) -> bool:
    """Determine if this request should force residential proxy (new conversation
    first request / subagent). Returns True to use residential (Rotating IP),
    False to go DIRECT (container's own network, no residential spend).

    Precise rule (verified against real OpenCode Desktop traffic):
      - subagent requests (x-opencode-agent* / x-opencode-task*): residential
        ONCE per subagent identity (session + agent name), then direct — a
        subagent run is a fresh identity but its continuation must not keep
        spending residential traffic.
      - a request whose x-opencode-session has NEVER used residential before
        AND whose message list is short (1-2 msgs, no assistant) → residential
        once; the session is then marked seen so ALL later requests of that
        session (even short ones) go direct.
      - no session header → fall back to the message-list heuristic ONLY once
        per conversation hash (tracked via _residential_seen_sessions)."""
    if not (RESIDENTIAL_FOR_NEW_CONVERSATION or RESIDENTIAL_FOR_SUBAGENT):
        return False  # Feature disabled

    sid = _extract_session_id(headers)
    messages = payload.get("messages", [])
    short_and_fresh = 1 <= len(messages) <= 2 and not any(m.get("role") == "assistant" for m in messages)

    # Detect subagent (heuristic: x-opencode-agent* or x-opencode-task* headers)
    subagent_name = None
    if RESIDENTIAL_FOR_SUBAGENT:
        for k, v in headers.items():
            kl = k.lower()
            if kl.startswith("x-opencode-agent") or kl.startswith("x-opencode-task"):
                subagent_name = kl
                break
    if subagent_name:
        # Residential ONCE per (session, subagent) identity; afterwards direct.
        key = (sid or "nosession") + "|sub:" + subagent_name
        with _residential_seen_lock:
            if key in _residential_seen_sessions:
                return False
            # First request of this subagent identity gets residential.
            _residential_seen_sessions.add(key)
            log.debug("[Smart Residential] Subagent first request (%s) → forcing residential proxy", key[:40])
            return True

    # New conversation: session-id based (precise) — only the FIRST request of
    # a session gets residential; subsequent requests go direct.
    if RESIDENTIAL_FOR_NEW_CONVERSATION:
        if sid:
            with _residential_seen_lock:
                if sid in _residential_seen_sessions:
                    return False  # same session already opened via residential
                if short_and_fresh:
                    _residential_seen_sessions.add(sid)
                    log.debug("[Smart Residential] New session first request (session=%s len=%d) → residential", sid[:12], len(messages))
                    return True
                # Session exists but this request isn't short/fresh — mark seen
                # anyway so a later short request of this session won't spend.
                _residential_seen_sessions.add(sid)
                return False
        else:
            # No session header: one-shot heuristic per conversation hash.
            conv_key = None
            first_user = next((m for m in messages if m.get("role") == "user"), None)
            if first_user:
                conv_key = "conv-" + hashlib.md5(_content_to_text(first_user.get("content", "")).encode(errors="ignore")).hexdigest()[:12]
            with _residential_seen_lock:
                if conv_key and conv_key in _residential_seen_sessions:
                    return False
                if short_and_fresh:
                    if conv_key:
                        _residential_seen_sessions.add(conv_key)
                    log.debug("[Smart Residential] New conversation detected (len=%d) → forcing residential", len(messages))
                    return True
                if conv_key:
                    _residential_seen_sessions.add(conv_key)
                return False

    return False  # Continuation → direct (no residential spend)


def normalize_proxy_url(url: str) -> str:
    """Normalize a SOCKS5 proxy URL to proxy-side DNS resolution (socks5h).

    With `socks5://` libcurl resolves the destination hostname on the client
    and sends the resolved IP to the proxy. Residential providers (e.g.
    Webshare) expect the hostname to be forwarded so they can route/account by
    destination, which is what `socks5h://` maps to (CURLPROXY_SOCKS5_HOSTNAME).
    """
    u = (url or "").strip()
    if u.lower().startswith("socks5://") and not u.lower().startswith("socks5h://"):
        return "socks5h://" + u[len("socks5://"):]
    return u


def load_proxy_list():
    global _proxy_nodes, _proxy_index, _proxy_window_start, pinned_index, static_node_mode
    proxies = []
    if PROXY_FILE.exists():
        try:
            with open(PROXY_FILE, "r", encoding="utf-8") as f:
                lines = [line.strip() for line in f if line.strip() and not line.startswith("#")]
                proxies.extend(normalize_proxy_url(line) for line in lines)
        except Exception as e:
            log.error(f"Error reading proxies.txt: {e}")
    env_proxies = os.environ.get("PROXY_LIST", "").strip()
    if env_proxies:
        proxies.extend([normalize_proxy_url(p.strip()) for p in env_proxies.split(",") if p.strip()])
    seen = set()
    nodes = []
    for p in proxies:
        if p in seen:
            continue
        seen.add(p)
        # A paid rotating residential proxy (e.g. Webshare) is tagged so the
        # egress selector can prefer it over the free xray pool.
        source = "residential" if ("webshare" in p.lower() or "residential" in p.lower()) else "xray"
        nodes.append(ProxyNode(p, source=source))
    with _proxy_lock:
        _proxy_nodes = nodes
        _proxy_index = 0
        _proxy_window_start = time.time()
        # Pool changed: clear stale pin/static state (indices may no longer
        # point at the same node, or the airport pool may be gone entirely).
        pinned_index = None
        static_node_mode = False
    if _proxy_nodes:
        log.info(f"Loaded {len(_proxy_nodes)} custom proxies into pool (rotation interval={PROXY_ROTATION_INTERVAL}s, probe={PROBE_INTERVAL}s).")


def _find_node(url: str) -> Optional[ProxyNode]:
    with _proxy_lock:
        for n in _proxy_nodes:
            if n.url == url:
                return n
    return None


def _egress_ip_for(proxies: Optional[Dict[str, str]]) -> Optional[str]:
    """Best-effort real egress IP for the selected proxy (from health probe).
    Falls back to host:port label when the node hasn't been probed yet."""
    if not proxies:
        return None
    url = proxies.get("https") or proxies.get("http")
    if not url:
        return None
    node = _find_node(url)
    if node and node.egress_ip:
        return node.egress_ip
    return None


def record_proxy_failure(url: Optional[str], escalate: bool = True) -> None:
    """Accumulate a failure: the more consecutive failures, the lower the
    trust (score -15). Never kills a node on a single failure.

    When `escalate` is True (real request failures) and the failed node is a
    free xray node, bump the xray->residential escalation streak.

    The residential node is the ONLY egress (airport pool removed) and its
    rotating IPs are intermittently slow — probe failures must NOT decay its
    score, otherwise the sole egress gets quarantined by probe noise."""
    if not url:
        return
    node = _find_node(url)
    if not node:
        return
    with _proxy_lock:
        node.fail_count += 1
        node.consecutive_fails += 1
        if node.source != "residential":
            node.score = max(0, node.score - SCORE_DECAY_FAIL)
        node.last_check = time.time()
        if escalate and node.source != "residential":
            global _xray_fail_streak
            _xray_fail_streak += 1
        if node.consecutive_fails >= CONSECUTIVE_FAIL_LIMIT:
            log.info(f"Proxy {node.url} degraded (score={node.score}, consecutive_fails={node.consecutive_fails}).")


def record_proxy_success(url: Optional[str], escalate: bool = True) -> None:
    if not url:
        return
    node = _find_node(url)
    if not node:
        return
    with _proxy_lock:
        node.success_count += 1
        node.consecutive_fails = 0
        node.score = min(100, node.score + SCORE_DECAY_SUCCESS)
        node.last_check = time.time()
        node.last_success_at = time.time()
        if escalate and node.source != "residential":
            global _xray_fail_streak
            _xray_fail_streak = 0


def _pick_airport_proxy() -> Optional[Dict[str, str]]:
    """Pick the next airport-pool (xray source) node as the egress for a
    continuation request, or None (WARP/direct) if no airport node is usable.

    Round-robins across healthy airport nodes. Honors a manual pin: if the
    pinned node is an airport node, keep returning it (static pinning). If only
    a residential node exists in the pool, there is nothing to use here → None
    so the caller falls back to WARP/direct (residential is reserved for
    NEW_SESSION and must not be spent on continuations)."""
    global _proxy_index
    with _proxy_lock:
        if pinned_index is not None and 0 <= pinned_index < len(_proxy_nodes):
            pinned = _proxy_nodes[pinned_index]
            if pinned.source == "xray":
                return {"http": pinned.url, "https": pinned.url}
        airport = [n for n in _proxy_nodes if n.source == "xray"]
        if not airport:
            return None
        node = airport[_proxy_index % len(airport)]
        _proxy_index = (_proxy_index + 1) % len(airport)
        return {"http": node.url, "https": node.url}


def _probe_proxy_node(node: ProxyNode) -> None:
    """Lightweight probe through the proxy (short timeout). Success adds
    score, failure decays it — the health loop keeps trust fresh. Also records
    the node's real egress IP for the dashboard."""
    try:
        r = _proxied_get(
            "https://api.ipify.org?format=json",
            {"http": node.url, "https": node.url},
            PROBE_TIMEOUT,
        )
        if r.status_code == 200:
            try:
                node.egress_ip = r.json().get("ip")
            except Exception:
                node.egress_ip = None
            record_proxy_success(node.url, escalate=False)
        else:
            node.egress_ip = None
            record_proxy_failure(node.url, escalate=False)
    except Exception:
        node.egress_ip = None
        record_proxy_failure(node.url, escalate=False)


def _probe_loop(stop_event: threading.Event) -> None:
    from concurrent.futures import ThreadPoolExecutor
    while not stop_event.is_set():
        try:
            with _proxy_lock:
                snapshot = list(_proxy_nodes)
            if snapshot:
                with ThreadPoolExecutor(max_workers=PROBE_CONCURRENCY) as pool:
                    pool.map(_probe_proxy_node, snapshot)
        except Exception as e:
            log.debug(f"probe loop error: {e}")
        stop_event.wait(PROBE_INTERVAL)


def _proxy_reload_loop(stop_event: threading.Event) -> None:
    """Hot-reload proxies.txt when airport-sync rewrites it (new/changed node
    pool). Watches file mtime; on change, reload the node pool in place. Keeps
    the residential proxy (env PROXY_LIST) merged so it is never lost."""
    last_mtime = None
    try:
        last_mtime = PROXY_FILE.stat().st_mtime if PROXY_FILE.exists() else None
    except Exception:
        pass
    while not stop_event.is_set():
        try:
            if PROXY_FILE.exists():
                mtime = PROXY_FILE.stat().st_mtime
                if last_mtime is not None and mtime != last_mtime:
                    load_proxy_list()
                    log.info("Hot-reloaded proxy pool from %s (airport-sync update).", PROXY_FILE)
                last_mtime = mtime
        except Exception as e:
            log.debug(f"proxy reload loop error: {e}")
        stop_event.wait(5)


def run_probe_now() -> None:
    """Probe all nodes once, synchronously (used by the manual re-probe API)."""
    with _proxy_lock:
        snapshot = list(_proxy_nodes)
    if snapshot:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=PROBE_CONCURRENCY) as pool:
            pool.map(_probe_proxy_node, snapshot)


def _proxy_display_ip(proxies: Optional[Dict[str, str]]) -> Optional[str]:
    """Return a human-readable identity for the proxy being used.

    Prefers the verified real egress IP captured by the health probe
    (node.egress_ip, what the upstream actually sees). Falls back to the
    host part of the proxy URL. Return None for direct (no proxy)."""
    if not proxies:
        return None
    url = proxies.get("https") or proxies.get("http")
    if not url:
        return None
    with _proxy_lock:
        for node in _proxy_nodes:
            if node.url == url and node.egress_ip:
                return node.egress_ip
    # Fallback: extract host from URL (strip scheme, credentials, port, path)
    stripped = url.split("@")[-1]
    host = stripped.split("/")[0]
    if ":" in host and not host.startswith("["):
        host = host.split(":")[0]
    # For the residential proxy, prefer its captured egress IP over the
    # proxy hostname so the dashboard shows the REAL IP opencode.ai sees.
    if "webshare" in host.lower() or "proxy" in host.lower():
        with _proxy_lock:
            for node in _proxy_nodes:
                if node.source == "residential" and node.egress_ip:
                    return node.egress_ip
    return host or None


def get_next_outbound_proxy(headers: dict = None, payload: dict = None) -> Optional[Dict[str, str]]:
    """Return the outbound proxy for the current request, or None for DIRECT.

    Egress policy (airport pool is the primary working channel):
      - New conversation first request / subagent request → residential proxy
        (auto-rotating IP) to break through Zen's IP blacklist.
      - ALL other requests (continuations) → an airport-pool node (source=
        "xray"), rotating across the multi-node pool so each continuation
        leaves through a different free airport IP. If no healthy airport node
        exists, fall back to None (WARP / direct).
      - If the residential node is unhealthy, fall back to direct (None).
    """
    global _proxy_index, _proxy_window_start, _xray_fail_streak, pinned_index, static_node_mode
    with _proxy_lock:
        if _proxy_nodes:
            if headers and payload and should_force_residential(headers, payload):
                residential = [n for n in _proxy_nodes if n.source == "residential"]
                if residential:
                    return {"http": residential[0].url, "https": residential[0].url}
                return None
            # Continuations / everything else → airport pool (round-robin).
            airport = [n for n in _proxy_nodes if n.source == "xray"]
            if airport:
                node = airport[_proxy_index % len(airport)]
                return {"http": node.url, "https": node.url}
            # No airport node → direct (WARP).
            return None
        custom_proxy = os.environ.get("CUSTOM_OUTBOUND_PROXY", "").strip()
        if custom_proxy:
            return {"http": custom_proxy, "https": custom_proxy}
        return None


def force_advance_outbound_proxy() -> None:
    """Immediately move to the next proxy, bypassing the rotation time window.
    Used when a 429 signals the current egress IP is rate-limited so the next
    retry leaves through a different node. Advances within the airport pool
    (residential nodes are handled separately and never consume pool index)."""
    global _proxy_index, _proxy_window_start
    with _proxy_lock:
        if _proxy_nodes:
            airport = [n for n in _proxy_nodes if n.source == "xray"]
            if airport:
                _proxy_index = (_proxy_index + 1) % len(airport)
            else:
                _proxy_index = (_proxy_index + 1) % len(_proxy_nodes)
            _proxy_window_start = time.time()


def get_proxy_health() -> List[dict]:
    with _proxy_lock:
        return [
            {
                "url": n.url,
                "score": n.score,
                "fail_count": n.fail_count,
                "success_count": n.success_count,
                "consecutive_fails": n.consecutive_fails,
                "last_success_at": n.last_success_at,
                "source": n.source,
                "egress_ip": n.egress_ip,
            }
            for n in _proxy_nodes
        ]


def signal_rate_limit_exhausted(model_name: str, category: str, retry_seconds: Optional[float] = None) -> None:
    """Write a flag file marking this model temporarily unavailable. Quota-type
    429s are marked unavailable for 8h (no auto-resume needed since new sessions
    re-run per R1/R2). Rate-limit 429s with huge Retry-After are capped at 2h.
    Watchdog auto-resume is DISABLED (new sessions are reliable, old session
    resume not needed). The flag surfaces cooldown in /metrics only."""
    try:
        data_dir = Path(os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db")).parent
        flag = data_dir / "rate_limit_flag.json"
        # Quota exhaustion: mark unavailable for 8h (user clears flag manually if needed)
        if category == "quota":
            cooldown = 8 * 3600  # 8 hours
        # Huge Retry-After: cap at 2h (original might be 9.5h, meaningless to wait)
        elif retry_seconds and retry_seconds > 7200:
            cooldown = 7200  # 2 hours
        else:
            cooldown = retry_seconds if retry_seconds is not None else 300
        payload = {
            "type": category,
            "model": model_name,
            "current_ip": get_cached_egress().get("ip"),
            "retry_seconds": cooldown,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ts": time.time(),
            "auto_resume_disabled": True,  # watchdog should NOT auto-resume
        }
        flag.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        log.warning("Rate-limit exhaustion flag written (%s, cooldown=%ds) -> %s", category, cooldown, flag)
    except Exception as e:
        log.error("Failed to write rate-limit flag: %s", e)


def read_rate_limit_flag() -> Optional[dict]:
    """Read the current 429 flag (if any) for the dashboard to surface.
    Enriches the raw flag with computed `active` / `remaining_seconds` so the
    dashboard can render the cooldown state without re-deriving it."""
    try:
        data_dir = Path(os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db")).parent
        flag = data_dir / "rate_limit_flag.json"
        if flag.exists():
            data = json.loads(flag.read_text(encoding="utf-8"))
            ts = data.get("ts") or data.get("timestamp") or time.time()
            retry_seconds = data.get("retry_seconds") or data.get("retry_after") or 0
            remaining = max(0.0, (ts + retry_seconds) - time.time())
            data["active"] = remaining > 0
            data["remaining_seconds"] = remaining
            return data
    except Exception as e:
        log.debug(f"read rate_limit flag error: {e}")
    return None


def maybe_retry_on_429(response, model_name: str, attempt: int, proxies: Optional[Dict[str, str]] = None, request_generation: int = 0):
    """Decide what to do with an upstream 429.

    Returns (should_retry, delay_seconds).
      - quota class  -> give up immediately (IP rotation cannot help an account/plan limit)
      - rate_limit   -> singleflight egress rotation + retry within the attempt budget
      - exhausted    -> signal the watchdog so it can resume the session later
    """
    category, retry_seconds, _ = classify_upstream_429(response)
    record_proxy_failure(proxies["https"] if proxies else None)
    outbound_ip = get_cached_egress().get("ip")
    if category == "quota":
        signal_rate_limit_exhausted(model_name, category, retry_seconds)
        log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
        return False, 0.0
    if attempt < MAX_RETRIES_ON_429:
        new_gen, rotated = rotate_egress_now(request_generation)
        # A huge Retry-After (e.g. 34463s) means the upstream window is far out —
        # retrying is pointless, surface the 429 now and let the watchdog resume later.
        if retry_seconds is not None and retry_seconds > 120:
            signal_rate_limit_exhausted(model_name, category, retry_seconds)
            log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, rotated)
            return False, 0.0
        delay = min(retry_seconds if retry_seconds is not None else 10.0, 60.0)
        log.warning(
            "Upstream %s for '%s' (attempt %s/%s) — egress rotate %s, retry in %.1fs (gen %s->%s)",
            category, model_name, attempt, MAX_RETRIES_ON_429,
            "done" if rotated else "skipped(already rotated)", delay, request_generation, new_gen,
        )
        log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, rotated)
        return True, delay
    signal_rate_limit_exhausted(model_name, category, retry_seconds)
    log_rate_limit_event(model_name, category, retry_seconds, outbound_ip, False)
    return False, 0.0

# -----------------------------------------------------------------------------
# SQLite — WAL mode + retry for concurrent safety
# -----------------------------------------------------------------------------
DB_FILE = Path(os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db"))
_db_lock = threading.Lock()

def _get_conn():
    conn = sqlite3.connect(str(DB_FILE), timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def _db_execute(statement: str, params=()):
    for attempt in range(3):
        try:
            with _db_lock:
                conn = _get_conn()
                try:
                    cursor = conn.cursor()
                    cursor.execute(statement, params)
                    conn.commit()
                    return cursor
                finally:
                    conn.close()
        except sqlite3.OperationalError as e:
            if "busy" in str(e).lower() and attempt < 2:
                time.sleep(0.1 * (attempt + 1))
                continue
            raise

def _db_fetchall(statement: str, params=()) -> list:
    for attempt in range(3):
        try:
            with _db_lock:
                conn = _get_conn()
                try:
                    cursor = conn.cursor()
                    cursor.execute(statement, params)
                    return cursor.fetchall()
                finally:
                    conn.close()
        except sqlite3.OperationalError as e:
            if "busy" in str(e).lower() and attempt < 2:
                time.sleep(0.1 * (attempt + 1))
                continue
            raise

def init_db():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    _db_execute("""
        CREATE TABLE IF NOT EXISTS model_usage (
            model_name TEXT PRIMARY KEY,
            requests INTEGER DEFAULT 0,
            prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            total_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _db_execute("""
        CREATE TABLE IF NOT EXISTS ip_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip TEXT,
            country TEXT,
            flag TEXT,
            timestamp TEXT,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _db_execute("""
        CREATE TABLE IF NOT EXISTS warp_quality (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            success INTEGER,
            latency_ms REAL,
            old_ip TEXT,
            new_ip TEXT
        )
    """)
    _db_execute("""
        CREATE TABLE IF NOT EXISTS active_flow_leases (
            lease_id TEXT PRIMARY KEY,
            expires_at REAL NOT NULL
        )
    """)
    # Historical 429-rate-limit events (model / category / Retry-After / egress IP
    # / whether an egress rotation happened). Unlike rate_limit_flag.json this is
    # append-only, so past 429s and their retry windows stay queryable.
    _db_execute("""
        CREATE TABLE IF NOT EXISTS rate_limit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT,
            category TEXT,
            retry_seconds REAL,
            ip TEXT,
            rotated INTEGER DEFAULT 0,
            timestamp TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)


def acquire_flow_lease() -> str:
    lease_id = uuid.uuid4().hex
    touch_flow_lease(lease_id)
    return lease_id


def touch_flow_lease(lease_id: str) -> None:
    _db_execute(
        "INSERT OR REPLACE INTO active_flow_leases (lease_id, expires_at) VALUES (?, ?)",
        (lease_id, time.time() + FLOW_LEASE_TTL_SECONDS),
    )


def release_flow_lease(lease_id: str) -> None:
    _db_execute("DELETE FROM active_flow_leases WHERE lease_id = ?", (lease_id,))

def log_ip_rotation_to_db(ip: str, country: str, flag: str, timestamp: str, reason: str):
    try:
        _db_execute(
            "INSERT INTO ip_history (ip, country, flag, timestamp, reason) VALUES (?, ?, ?, ?, ?)",
            (ip, country, flag, timestamp, reason)
        )
    except Exception as e:
        log.error(f"Failed to log IP rotation to DB: {e}")

def load_ip_history_from_db() -> List[Dict[str, any]]:
    if not DB_FILE.exists():
        return []
    try:
        rows = _db_fetchall(
            "SELECT ip, country, flag, timestamp, reason FROM ip_history ORDER BY id DESC LIMIT ?",
            (IP_HISTORY_LIMIT * 3,)
        )
        # Filter out stale WARP-era records written by the dead warp-rotator
        # (those IPs were never the real egress). Keep only REAL rotations.
        _WARP_REASONS = ("Scheduled Interval", "Remote HTTP Dashboard Trigger")
        filtered = [r for r in rows if r[4] not in _WARP_REASONS][:IP_HISTORY_LIMIT]
        history = []
        for r in reversed(filtered):
            history.append({
                "ip": r[0], "country": r[1], "flag": r[2],
                "timestamp": r[3], "reason": r[4]
            })
        return history
    except Exception as e:
        log.error(f"Error loading IP history from DB: {e}")
        return []


def log_rate_limit_event(model: str, category: str, retry_seconds: Optional[float], ip: Optional[str], rotated: bool):
    """Append a 429 event to the persisted history. Every upstream 429 passes
    through maybe_retry_on_429, so hooking here captures each occurrence with its
    Retry-After value and whether an egress rotation was actually performed."""
    try:
        _db_execute(
            "INSERT INTO rate_limit_events (model, category, retry_seconds, ip, rotated, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (model, category, retry_seconds, ip or None, 1 if rotated else 0,
             time.strftime("%Y-%m-%dT%H:%M:%S")),
        )
    except Exception as e:
        log.error(f"Failed to log rate-limit event to DB: {e}")


def load_rate_limit_events(limit: int = 10) -> list:
    """Most recent 429 events, oldest-first within the returned window."""
    if not DB_FILE.exists():
        return []
    try:
        rows = _db_fetchall(
            "SELECT model, category, retry_seconds, ip, rotated, timestamp "
            "FROM rate_limit_events ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [
            {
                "model": r[0], "category": r[1], "retry_seconds": r[2], "ip": r[3],
                "rotated": bool(r[4]), "timestamp": r[5],
            }
            for r in reversed(rows)
        ]
    except Exception as e:
        log.error(f"Error loading rate-limit events from DB: {e}")
        return []

def load_metrics_from_db() -> Dict[str, Dict[str, any]]:
    if not DB_FILE.exists():
        return {}
    try:
        rows = _db_fetchall(
            "SELECT model_name, requests, prompt_tokens, completion_tokens, total_tokens, estimated_cost_usd FROM model_usage"
        )
        stats = {}
        for r in rows:
            stats[r[0]] = {
                "requests": r[1], "prompt_tokens": r[2],
                "completion_tokens": r[3], "total_tokens": r[4],
                "estimated_cost_usd": r[5]
            }
        return stats
    except Exception as e:
        log.error(f"Error loading metrics from DB: {e}")
        return {}

# -----------------------------------------------------------------------------
# Prometheus Metrics
# -----------------------------------------------------------------------------
prom_requests_total = Counter("proxy_requests_total", "Total proxied requests", ["model", "endpoint"])
prom_requests_success = Counter("proxy_requests_success", "Successful proxied requests", ["model"])
prom_requests_rate_limited = Counter("proxy_requests_rate_limited", "Rate-limited requests", ["model"])
prom_rotation_count = Counter("proxy_rotations_total", "Total WARP rotations")
prom_active_flows = Gauge("proxy_active_flows", "Currently active streaming flows")
prom_request_duration = Histogram("proxy_request_duration_seconds", "Request duration", ["model", "endpoint"],
                                   buckets=(0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0))
prom_warp_health = Gauge("proxy_warp_health", "WARP health (1=healthy, 0=unhealthy)")

# -----------------------------------------------------------------------------
# curl_cffi Session Pool — keyed by (endpoint, egress_generation)
# -----------------------------------------------------------------------------
# Every effective egress switch bumps egress_generation, so a request on a new
# generation can NEVER reuse a connection established under an old egress (R1).
# Old-generation sessions are reaped lazily once their refcount hits 0.
_session_pool: Dict[Tuple[str, int], "SessionType"] = {}
_session_refcount: Dict[Tuple[str, int], int] = {}
_session_pool_lock = threading.Lock()
SessionType = None  # resolved at first use

# Egress generation + singleflight rotation lock (R1 + R2)
egress_generation = 0
egress_rotation_lock = threading.Lock()
# Optional minimal safety net against generation cascade when a freshly rotated
# node immediately 429s. 0 disables it.
ROTATION_COOLDOWN_SECONDS = float(os.environ.get("ROTATION_COOLDOWN_SECONDS", "0"))
_last_rotation_ts = 0.0


def _resolve_session_type():
    global SessionType
    if SessionType is None:
        from curl_cffi.requests import Session as SessionType
    return SessionType


def _session_kwargs():
    kwargs = {}
    if not ENABLE_HTTP2:
        from curl_cffi import CurlHttpVersion
        kwargs["http_version"] = CurlHttpVersion.V1_1
    # Force IPv4 DNS resolution for proxied targets. The Webshare residential
    # proxy cannot complete SOCKS5 connections to IPv6 destinations (curl 97),
    # so without this every residential-proxy request/probe fails. Local xray
    # nodes (host.docker.internal) are unaffected.
    from curl_cffi.const import CurlOpt
    kwargs["curl_options"] = {CurlOpt.IPRESOLVE: 1}
    return kwargs


def _proxied_get(url: str, proxies: Dict[str, str], timeout: float):
    """GET through a proxy using a session that forces IPv4 resolution.
    Required for the Webshare residential proxy (IPv6 SOCKS5 fails)."""
    _resolve_session_type()
    sess = SessionType(**_session_kwargs())
    try:
        return sess.get(url, impersonate="chrome124", proxies=proxies, timeout=timeout)
    finally:
        try:
            sess.close()
        except Exception:
            pass


@contextmanager
def session_for(endpoint: str, generation: int):
    """Borrow a session bound to (endpoint, generation). Created on first use
    for that key and reused; old-generation sessions are never returned here
    and are reaped when idle (refcount 0). The pool lock is NOT held across the
    yielded request, so the event loop stays free."""
    _resolve_session_type()
    key = (endpoint, generation)
    with _session_pool_lock:
        sess = _session_pool.get(key)
        if sess is None:
            sess = SessionType(**_session_kwargs())
            _session_pool[key] = sess
            _session_refcount[key] = 0
        _session_refcount[key] += 1
        _reap_old_sessions(generation)
    try:
        yield sess
    finally:
        with _session_pool_lock:
            _session_refcount[key] = max(0, _session_refcount.get(key, 1) - 1)


def _reap_old_sessions(current_gen: int) -> None:
    """Close sessions from generations older than current_gen with no active
    borrowers. Safe: a session still held by an in-flight request has
    refcount > 0 and is skipped, so we never kill an active connection."""
    dead = [k for k, rc in _session_refcount.items() if k[1] < current_gen and rc == 0]
    for k in dead:
        sess = _session_pool.pop(k, None)
        _session_refcount.pop(k, None)
        try:
            sess.close()
        except Exception:
            pass


def create_fresh_session(is_stream: bool):
    _resolve_session_type()
    return SessionType(**_session_kwargs())


def bump_egress_generation() -> int:
    """Advance the egress generation. Call ONLY when the effective egress
    identity actually changes (auto 429 rotate, manual rotate/pin/advance,
    mode change). NOT for health probes / metrics / dashboard refresh."""
    global egress_generation
    with egress_rotation_lock:
        egress_generation += 1
        return egress_generation


def rotate_egress_now(request_generation: int) -> tuple:
    """Singleflight egress rotation (R2). Under the rotation lock, re-check the
    generation: if the caller's generation is still current, perform ONE
    effective switch (advance proxy + bump generation). Otherwise another
    request already rotated for us — skip and let the caller retry on the new
    generation. Returns (current_generation, did_rotate)."""
    global egress_generation, _last_rotation_ts
    with egress_rotation_lock:
        if request_generation != egress_generation:
            return egress_generation, False
        now = time.time()
        if ROTATION_COOLDOWN_SECONDS > 0 and (now - _last_rotation_ts) < ROTATION_COOLDOWN_SECONDS:
            return egress_generation, False
        force_advance_outbound_proxy()
        egress_generation += 1
        _last_rotation_ts = now
        return egress_generation, True


def _close_all_sessions():
    with _session_pool_lock:
        for key, sess in _session_pool.items():
            try:
                sess.close()
            except Exception:
                pass
        _session_pool.clear()
        _session_refcount.clear()

_discovery_stop = threading.Event()

# -----------------------------------------------------------------------------
# Request Queue (drains during rotation)
# -----------------------------------------------------------------------------
_rotation_in_progress = threading.Event()
_request_drain_event = asyncio.Event()
_request_drain_event.set()

async def wait_for_rotation_drain():
    if _rotation_in_progress.is_set():
        await asyncio.wait_for(_request_drain_event.wait(), timeout=15)

def signal_rotation_start():
    _rotation_in_progress.set()
    _request_drain_event.clear()

def signal_rotation_done():
    _rotation_in_progress.clear()
    _request_drain_event.set()

# -----------------------------------------------------------------------------
# Dual-WARP (active/passive tracking)
# -----------------------------------------------------------------------------
_dual_warp = {
    "active_ip": None,
    "standby_ip": None,
    "active_registration": "primary",
}
_dual_warp_lock = threading.Lock()

def swap_warp_registration():
    with _dual_warp_lock:
        _dual_warp["active_registration"] = (
            "standby" if _dual_warp["active_registration"] == "primary" else "primary"
        )
        return _dual_warp["active_registration"]

# -----------------------------------------------------------------------------
# Model pricing reference (USD per 1M tokens)
# -----------------------------------------------------------------------------
MODEL_PRICING = {
    "deepseek-v4-flash-free": {"input_per_1m": 0.15, "output_per_1m": 0.60},
    "mimo-v2.5-free": {"input_per_1m": 0.20, "output_per_1m": 0.80},
    "qwen3.6-plus-free": {"input_per_1m": 0.40, "output_per_1m": 1.20},
    "minimax-m3-free": {"input_per_1m": 0.30, "output_per_1m": 1.00},
    "nemotron-3-ultra-free": {"input_per_1m": 0.25, "output_per_1m": 0.90},
    "ling-3.0-flash-free": {"input_per_1m": 0.15, "output_per_1m": 0.50},
    "laguna-s-2.1-free": {"input_per_1m": 0.20, "output_per_1m": 0.70},
}

_model_usage_lock = threading.Lock()

def track_token_usage(model_name: str, prompt_tokens: int = 0, completion_tokens: int = 0):
    global model_usage_stats
    pricing = MODEL_PRICING.get(model_name, {"input_per_1m": 0.20, "output_per_1m": 0.80})
    prompt_cost = (prompt_tokens / 1_000_000) * pricing["input_per_1m"]
    completion_cost = (completion_tokens / 1_000_000) * pricing["output_per_1m"]
    cost = prompt_cost + completion_cost

    with _model_usage_lock:
        if model_name not in model_usage_stats:
            model_usage_stats[model_name] = {
                "requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "estimated_cost_usd": 0.0
            }
        model_usage_stats[model_name]["requests"] += 1
        model_usage_stats[model_name]["prompt_tokens"] += prompt_tokens
        model_usage_stats[model_name]["completion_tokens"] += completion_tokens
        model_usage_stats[model_name]["total_tokens"] += (prompt_tokens + completion_tokens)
        model_usage_stats[model_name]["estimated_cost_usd"] += cost

    try:
        _db_execute("""
            INSERT INTO model_usage (model_name, requests, prompt_tokens, completion_tokens, total_tokens, estimated_cost_usd)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_name) DO UPDATE SET
                requests = requests + excluded.requests,
                prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                completion_tokens = completion_tokens + excluded.completion_tokens,
                total_tokens = total_tokens + excluded.total_tokens,
                estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                updated_at = CURRENT_TIMESTAMP
        """, (model_name, 1, prompt_tokens, completion_tokens, prompt_tokens + completion_tokens, cost))
    except Exception as e:
        log.error(f"Failed to persist metrics to SQLite: {e}")

# -----------------------------------------------------------------------------
# WARP Quality Metrics
# -----------------------------------------------------------------------------
warp_quality_stats = {
    "total_attempts": 0, "successful_rotations": 0, "failed_rotations": 0,
    "last_latency_ms": 0.0, "avg_latency_ms": 0.0
}
_warp_quality_lock = threading.Lock()

def record_warp_rotation(success: bool, latency_ms: float = 0, old_ip: str = "", new_ip: str = ""):
    with _warp_quality_lock:
        warp_quality_stats["total_attempts"] += 1
        if success:
            warp_quality_stats["successful_rotations"] += 1
            warp_quality_stats["last_latency_ms"] = latency_ms
            n = warp_quality_stats["successful_rotations"]
            warp_quality_stats["avg_latency_ms"] = (
                (warp_quality_stats["avg_latency_ms"] * (n - 1) + latency_ms) / n
            )
        else:
            warp_quality_stats["failed_rotations"] += 1
    try:
        _db_execute(
            "INSERT INTO warp_quality (timestamp, success, latency_ms, old_ip, new_ip) VALUES (?, ?, ?, ?, ?)",
            (time.strftime("%Y-%m-%d %H:%M:%S"), 1 if success else 0, latency_ms, old_ip, new_ip)
        )
    except Exception:
        pass

# -----------------------------------------------------------------------------
# Backoff helper
# -----------------------------------------------------------------------------
def compute_backoff_delay(attempt: int, base: float = 1.0, cap: int = BACKOFF_CAP) -> float:
    return min(base * (2 ** (attempt - 1)), cap) + random.uniform(0.5, 1.5)

# -----------------------------------------------------------------------------
# Jinja2 Templates
# -----------------------------------------------------------------------------
_templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

# -----------------------------------------------------------------------------
model_usage_stats: Dict[str, Dict[str, float]] = {}

# Configuration & Dynamic Discovery
# -----------------------------------------------------------------------------
PORT = int(os.environ.get("OPENCODE_ZEN_PORT", "8000"))
HOST = os.environ.get("OPENCODE_ZEN_HOST", "127.0.0.1")
TARGET_ZEN_BASE = os.environ.get("OPENCODE_ZEN_TARGET_BASE", "https://opencode.ai/zen/v1")
TARGET_ZEN_URL = f"{TARGET_ZEN_BASE}/chat/completions"
TARGET_ZEN_ANTHROPIC_URL = f"{TARGET_ZEN_BASE}/messages"
TARGET_ZEN_RESPONSES_URL = f"{TARGET_ZEN_BASE}/responses"

MAX_RETRIES_ON_429 = int(os.environ.get("MAX_RETRIES_ON_429", "8"))
INITIAL_BACKOFF = float(os.environ.get("INITIAL_BACKOFF", "1"))
WARP_ROTATOR_URL = os.environ.get("WARP_ROTATOR_URL", "http://127.0.0.1:8001").rstrip("/")
CORS_ALLOW_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("CORS_ALLOW_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000").split(",")
    if origin.strip()
]

metrics = {
    "total_requests": 0,
    "successful_requests": 0,
    "rate_limited_requests": 0,
    "fallback_triggered": 0,
    "discovered_models_count": 0,
    "start_time": time.time()
}

# -----------------------------------------------------------------------------
# Egress metadata cache — keeps /metrics & /health off the slow external IP
# lookups (ipify / ip-api) so the dashboard refresh stays instant instead of
# blocking on a multi-second public-network round trip per request.
# -----------------------------------------------------------------------------
EGRESS_CACHE_TTL_SECONDS = int(os.environ.get("EGRESS_CACHE_TTL_SECONDS", "60"))
_egress_cache_stop = threading.Event()
_egress_cache = {
    "ip": None,
    "location": {"country": "Unknown", "flag": "🌐"},
    "rotator_status": None,
    "updated_at": 0.0,
}
_egress_cache_lock = threading.Lock()


def verify_ip_via_proxy(proxies: Optional[Dict[str, str]]) -> Optional[str]:
    """Fetch the public egress IP as seen through the given proxy (the real
    traffic exit). Returns None if the node is unreachable."""
    if not proxies:
        return None
    try:
        r = _proxied_get(
            "https://api.ipify.org?format=json",
            proxies,
            10,
        )
        if r.status_code == 200:
            return r.json().get("ip")
    except Exception as e:
        log.debug(f"egress cache: IP verify via proxy failed: {e}")
    return None


def _refresh_egress_cache() -> None:
    """Refresh cached public IP / location / rotator status in the background.

    Two egress identities are tracked because traffic is split:
      - "ip" (direct): the container's own network / WARP egress — used by
        continuation requests (the majority of traffic).
      - "residential_ip": the webshare rotating proxy egress — used only for
        new-conversation / subagent opening requests.
    The dashboard shows both so the displayed IP always matches what
    opencode.ai actually sees for the corresponding request type.
    """
    global _egress_cache
    rotator_rotations = rotation_count
    rotator_history: list = []

    try:
        r = cffi_requests.get(f"{WARP_ROTATOR_URL}/status", impersonate="chrome124", timeout=4)
        if r.status_code == 200:
            rdata = r.json()
            rotator_rotations = rdata.get("rotations", rotation_count)
            rotator_history = rdata.get("history", [])
    except Exception as e:
        log.debug(f"egress cache: rotator status fetch failed: {e}")

    # Direct egress (WARP) — what continuation traffic actually uses.
    proxies = get_next_outbound_proxy()
    ip = None
    if proxies:
        ip = verify_ip_via_proxy(proxies)
    else:
        ip = get_public_ip()
    location = get_ip_location(ip) if ip else {"country": "Unknown", "flag": "🌐"}

    # Residential egress — what new-conversation/subagent traffic actually uses.
    res_ip = None
    residential = [n for n in _proxy_nodes if n.source == "residential"]
    if residential:
        rp = {"http": residential[0].url, "https": residential[0].url}
        res_ip = verify_ip_via_proxy(rp)
    res_location = get_ip_location(res_ip) if res_ip else {"country": "Unknown", "flag": "🌐"}

    with _egress_cache_lock:
        _egress_cache = {
            "ip": ip,
            "location": location or {"country": "Unknown", "flag": "🌐"},
            "residential_ip": res_ip,
            "residential_location": res_location or {"country": "Unknown", "flag": "🌐"},
            "rotator_status": {"rotations": rotator_rotations, "history": rotator_history},
            "updated_at": time.time(),
        }


def _egress_cache_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            _refresh_egress_cache()
        except Exception as e:
            log.debug(f"egress cache refresh error: {e}")
        stop_event.wait(EGRESS_CACHE_TTL_SECONDS)


def get_cached_egress() -> dict:
    with _egress_cache_lock:
        return dict(_egress_cache)


DEFAULT_FREE_MODELS = [
    {"id": "deepseek-v4-flash-free", "name": "DeepSeek V4 Flash Free"},
    {"id": "mimo-v2.5-free", "name": "MiMo V2.5 Free"},
    {"id": "qwen3.6-plus-free", "name": "Qwen 3.6 Plus Free"},
    {"id": "minimax-m3-free", "name": "MiniMax M3 Free"},
    {"id": "nemotron-3-ultra-free", "name": "Nemotron 3 Ultra Free"},
]

discovered_models: List[Dict[str, str]] = DEFAULT_FREE_MODELS.copy()
_discovery_lock = threading.Lock()

LOG_FORMAT = os.environ.get("LOG_FORMAT", "text").lower()
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_LEVEL_VALUE = getattr(logging, LOG_LEVEL, logging.INFO)

if LOG_FORMAT == "json":
    _handler = logging.StreamHandler()
    _handler.setFormatter(JSONFormatter())
    logging.basicConfig(level=LOG_LEVEL_VALUE, handlers=[_handler], force=True)
else:
    logging.basicConfig(
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        level=LOG_LEVEL_VALUE,
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
log = logging.getLogger("zen_server")

@asynccontextmanager
async def lifespan(application: FastAPI):
    global model_usage_stats
    init_db()
    model_usage_stats = load_metrics_from_db()
    init_affinity()
    _discovery_stop.clear()
    _egress_cache_stop.clear()
    _probe_stop.clear()
    _proxy_reload_stop.clear()
    _refresh_egress_cache()
    threading.Thread(target=discover_models_task, daemon=True).start()
    threading.Thread(target=_egress_cache_loop, args=(_egress_cache_stop,), daemon=True).start()
    threading.Thread(target=_probe_loop, args=(_probe_stop,), daemon=True).start()
    threading.Thread(target=_proxy_reload_loop, args=(_proxy_reload_stop,), daemon=True).start()
    yield
    _close_all_sessions()
    _discovery_stop.set()
    _egress_cache_stop.set()
    _probe_stop.set()
    _proxy_reload_stop.set()

app = FastAPI(title="OpenCode Zen v3.0 Ultra Resilient Proxy", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

def discover_models_task():
    global discovered_models
    while not _discovery_stop.is_set():
        try:
            req = UrlRequest(
                f"{TARGET_ZEN_BASE}/models",
                headers={"Authorization": "Bearer public", "User-Agent": "Mozilla/5.0"}
            )
            with urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models_data = data.get("data", [])
                if models_data:
                    new_models = []
                    for m in models_data:
                        m_id = m.get("id", "")
                        if "free" in m_id.lower() or "zen" in m_id.lower():
                            new_models.append({"id": m_id, "name": m_id.replace("-", " ").title()})
                    
                    if new_models:
                        with _discovery_lock:
                            discovered_models = new_models
                            metrics["discovered_models_count"] = len(discovered_models)
                        log.info(f"Auto-Discovery refreshed: {len(discovered_models)} active model(s) fetched.")
        except Exception as e:
            log.debug(f"Auto-Discovery fallback active: {e}")
        _discovery_stop.wait(300)

class FlowContext:
    def __enter__(self):
        global active_flows_count
        with flow_lock:
            active_flows_count += 1
            prom_active_flows.set(active_flows_count)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        global active_flows_count
        with flow_lock:
            active_flows_count = max(0, active_flows_count - 1)
            prom_active_flows.set(active_flows_count)

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatCompletionRequest(BaseModel):
    model: str = Field(default="deepseek-v4-flash-free")
    messages: List[ChatMessage]
    stream: Optional[bool] = False
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = None

def get_realistic_headers() -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": "Bearer public",
        "Accept": "application/json, text/event-stream, */*",
        "User-Agent": "OpenCode-IP-Rotator/1.0",
    }


SAFE_UPSTREAM_HEADERS = {
    "content-type",
    "retry-after",
    "x-request-id",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "cf-ray",
}
SENSITIVE_LOG_KEYS = {"authorization", "api_key", "apikey", "token", "password", "secret"}


def redact_for_log(value):
    if isinstance(value, dict):
        return {
            key: "[redacted]"
            if any(marker in key.lower().replace("-", "_") for marker in SENSITIVE_LOG_KEYS)
            else redact_for_log(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_for_log(item) for item in value]
    if isinstance(value, str) and len(value) > 1000:
        return value[:1000] + "...[truncated]"
    return value


def log_upstream_response(response, model_name: str, endpoint: str, attempt: int, uses_proxy: bool) -> None:
    headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower() in SAFE_UPSTREAM_HEADERS
    }
    log.debug(
        "Upstream response model=%s endpoint=%s attempt=%s status=%s uses_proxy=%s headers=%s",
        model_name,
        endpoint,
        attempt,
        response.status_code,
        uses_proxy,
        headers,
    )


def upstream_rate_limit_response(response, model_name: str) -> JSONResponse:
    category, retry_seconds, payload = classify_upstream_429(response)
    headers = {"X-Rate-Limit-Reason": category}
    if retry_seconds is not None:
        headers["Retry-After"] = str(retry_seconds)
    log.warning(
        "Upstream 429 for model '%s' classified as %s (retry_after=%s); headers=%s payload=%s",
        model_name,
        category,
        retry_seconds,
        {key: value for key, value in response.headers.items() if key.lower() in SAFE_UPSTREAM_HEADERS},
        redact_for_log(payload),
    )
    return JSONResponse(status_code=429, content=payload, headers=headers)


def rotate_egress(reason: str) -> tuple[bool, Optional[str]]:
    """Request rotation from the service that owns the shared WARP namespace."""
    try:
        response = cffi_requests.post(f"{WARP_ROTATOR_URL}/rotate", timeout=35)
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        if response.status_code == 200 and data.get("status") == "success":
            return True, data.get("verified_ip")
        return False, None
    except Exception as exc:
        log.warning("Rotator request failed: %s", exc)
        return False, None

class EmptyStreamError(Exception):
    """Raised when upstream returns an empty or truncated stream without valid content/tool calls."""
    pass


async def _prepare_stream(stream_gen) -> AsyncGenerator[bytes, None]:
    """Section 21: pre-pull the FIRST SSE chunk BEFORE anything is committed to
    the client. Empty/truncated streams raise EmptyStreamError here (while the
    handler can still retry); once this returns, the stream is 'committed' and
    later failures are surfaced to the client, never transparently replayed.

    The pre-pull also eagerly closes the underlying upstream session (the
    stream_response finally block) when the stream is rejected."""
    try:
        first = await stream_gen.__anext__()
    except StopAsyncIteration:
        raise EmptyStreamError("Upstream returned empty response stream")
    except EmptyStreamError:
        raise
    except Exception as exc:
        log.error(f"Stream prewarm failed: {type(exc).__name__}: {exc}")
        raise EmptyStreamError("Upstream returned truncated response stream")

    async def _chained():
        yield first
        async for chunk in stream_gen:
            yield chunk

    return _chained()


def normalize_stream_chunk(raw: bytes) -> bytes:
    """Ensure each SSE data chunk has a 'content' key in delta.

    Some upstream models (e.g. hy3-free) emit deltas like
    {"delta":{"reasoning_content":"The"}} without a 'content' key,
    which breaks OpenAI-compatible clients (opencode JSON parsing).
    We rewrite the chunk so delta always contains content (None when absent).
    Non-JSON lines (keepalive, comments) and [DONE] pass through untouched.
    """
    try:
        text = raw.decode("utf-8", errors="ignore").strip()
        if not text.startswith("data:"):
            return raw
        payload = text[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            return raw
        obj = json.loads(payload)
        choices = obj.get("choices")
        if isinstance(choices, list) and choices:
            for ch in choices:
                if isinstance(ch, dict):
                    delta = ch.get("delta")
                    if isinstance(delta, dict) and "content" not in delta:
                        delta["content"] = None
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    except Exception:
        return raw


async def stream_response(response, model_name: str, session=None) -> AsyncGenerator[bytes, None]:
    loop = asyncio.get_event_loop()
    global active_flows_count

    with flow_lock:
        active_flows_count += 1
        prom_active_flows.set(active_flows_count)
    lease_id = await asyncio.to_thread(acquire_flow_lease)

    async def keep_flow_lease_alive():
        try:
            while True:
                await asyncio.sleep(FLOW_LEASE_HEARTBEAT_SECONDS)
                await asyncio.to_thread(touch_flow_lease, lease_id)
        except asyncio.CancelledError:
            return

    lease_heartbeat = asyncio.create_task(keep_flow_lease_alive())

    chunk_count = 0
    last_raw_line = ""
    buffered_lines = []
    has_meaningful_content = False

    try:
        def get_next_line(iter_lines):
            try:
                return next(iter_lines)
            except StopIteration:
                return "STOP_ITERATION"
            except Exception as exc:
                log.error(f"[STREAM DEBUG] Upstream socket/connection error for '{model_name}': {type(exc).__name__}: {exc}")
                return "SOCKET_ERROR"

        line_iter = response.iter_lines()

        # Step 1: Buffer up to 10 initial lines or until we confirm non-empty content
        while len(buffered_lines) < 10:
            item = await loop.run_in_executor(None, get_next_line, line_iter)
            if item in ("STOP_ITERATION", "SOCKET_ERROR"):
                break

            line = item
            if line:
                raw_text = line.decode("utf-8", errors="ignore").strip()
                if raw_text and not raw_text.startswith(":"):
                    buffered_lines.append(line)
                    if "content" in raw_text or "tool_calls" in raw_text or "reasoning_content" in raw_text:
                        # Check if it's not just an empty choices array
                        if '"choices":[]' not in raw_text.replace(" ", ""):
                            has_meaningful_content = True
                            break

        # If stream ended prematurely without producing any meaningful content or tool calls
        if not has_meaningful_content and len(buffered_lines) < 4:
            all_buffered = "".join([l.decode("utf-8", errors="ignore") for l in buffered_lines])
            if '"choices":[]' in all_buffered.replace(" ", "") or len(buffered_lines) == 0:
                log.warning(f"[STREAM RECOVERY] Upstream returned empty/truncated stream for '{model_name}'. Triggering IP rotation & raising EmptyStreamError.")
                raise EmptyStreamError("Upstream returned empty response stream")

        # Yield buffered initial lines
        for b_line in buffered_lines:
            chunk_count += 1
            yield normalize_stream_chunk(b_line) + b"\n"

        # Step 2: Continue streaming remaining lines
        while True:
            item = await loop.run_in_executor(None, get_next_line, line_iter)
            if item == "STOP_ITERATION":
                log.info(f"[STREAM DEBUG] Upstream reached natural StopIteration for '{model_name}'. Total lines: {chunk_count}")
                break
            if item == "SOCKET_ERROR":
                log.warning(f"[STREAM DEBUG] Upstream connection aborted via socket error for '{model_name}'. Lines sent: {chunk_count}")
                break

            line = item
            if line:
                chunk_count += 1
                try:
                    last_raw_line = line.decode("utf-8", errors="ignore")
                except Exception:
                    pass
                yield normalize_stream_chunk(line) + b"\n"
            else:
                yield b"\n"

        log.info(f"Streaming completed successfully for model '{model_name}' ({chunk_count} lines sent).")
        yield b"\ndata: [DONE]\n\n"
    except EmptyStreamError:
        raise
    except GeneratorExit:
        log.warning(f"[STREAM DEBUG] Client (OpenCode) explicitly closed/aborted SSE connection prematurely for '{model_name}' after {chunk_count} lines.")
    except Exception as e:
        log.error(f"Stream exception caught for model '{model_name}': {type(e).__name__}: {e}", exc_info=True)
        yield b"\ndata: [DONE]\n\n"
    finally:
        lease_heartbeat.cancel()
        await asyncio.gather(lease_heartbeat, return_exceptions=True)
        await asyncio.to_thread(release_flow_lease, lease_id)
        with flow_lock:
            active_flows_count = max(0, active_flows_count - 1)
            prom_active_flows.set(active_flows_count)
        if session:
            try:
                session.close()
            except Exception:
                pass

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    return _templates.TemplateResponse(request=request, name="dashboard.html")

@app.get("/metrics-prometheus")
async def metrics_prometheus():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

@app.post("/api/rotate")
async def manual_rotate():
    global proxy_rotation_count
    signal_rotation_start()
    try:
        started = time.monotonic()
        # Rotate the REAL traffic exit. With the airport pool removed there is
        # only the residential node, so advancing the round-robin index alone
        # never changes anything — the rotating proxy hands out a NEW IP per
        # connection. Force a fresh residential connection and verify its
        # (new) egress IP. If residential is unavailable, fall back to direct.
        new_ip = None
        proxies = None
        for _ in range(3):
            force_advance_outbound_proxy()
            proxies = get_next_outbound_proxy()
            if not proxies:
                # No pool node (or direct-only mode): fall back to the
                # residential node explicitly for the rotation verification.
                residential = [n for n in _proxy_nodes if n.source == "residential"]
                if residential:
                    proxies = {"http": residential[0].url, "https": residential[0].url}
            if not proxies:
                break
            new_ip = await asyncio.to_thread(verify_ip_via_proxy, proxies)
            if new_ip:
                break
        if new_ip:
            try:
                loc = get_ip_location(new_ip) or {"country": "Unknown", "flag": "🌐"}
            except Exception:
                loc = {"country": "Unknown", "flag": "🌐"}
            try:
                log_ip_rotation_to_db(
                    new_ip, loc.get("country", "Unknown"), loc.get("flag", "🌐"),
                    time.strftime("%Y-%m-%d %H:%M:%S"), "Manual rotate (via proxy)",
                )
            except Exception as e:
                log.debug(f"rotate log failed: {e}")
            with _proxy_rotation_lock:
                proxy_rotation_count += 1
            bump_egress_generation()
            await asyncio.to_thread(_refresh_egress_cache)
            return {"status": "success", "verified_ip": new_ip}
        raise HTTPException(status_code=503, detail="Proxy rotation did not complete (no reachable node)")
    finally:
        signal_rotation_done()

@app.get("/api/egress")
async def get_egress_mode():
    return {"mode": egress_mode}


@app.post("/api/egress")
async def set_egress_mode(payload: dict = None):
    global egress_mode, _xray_fail_streak, pinned_index
    mode = (payload or {}).get("mode", "auto")
    if mode not in ("auto", "xray", "residential"):
        raise HTTPException(status_code=400, detail="mode must be one of: auto, xray, residential")
    with _egress_mode_lock:
        egress_mode = mode
        _xray_fail_streak = 0  # avoid a stale streak forcing residential right after switching to xray
        pinned_index = None    # mode selection overrides a manual pin
    bump_egress_generation()
    await asyncio.to_thread(_refresh_egress_cache)
    return {"mode": egress_mode}


@app.post("/api/egress/advance")
async def advance_egress():
    global proxy_rotation_count, pinned_index
    pinned_index = None  # manual stepping overrides a pin
    force_advance_outbound_proxy()
    bump_egress_generation()
    with _proxy_rotation_lock:
        proxy_rotation_count += 1
    # Verify the new egress through a real connection. With only the
    # residential node in the pool, advancing the index doesn't change the
    # node — but the rotating proxy issues a NEW IP per connection, so verify
    # through it (fall back to residential explicitly when the selector
    # returns None / direct). Report the new IP back to the dashboard.
    proxies = get_next_outbound_proxy()
    if not proxies:
        residential = [n for n in _proxy_nodes if n.source == "residential"]
        if residential:
            proxies = {"http": residential[0].url, "https": residential[0].url}
    new_ip = await asyncio.to_thread(verify_ip_via_proxy, proxies) if proxies else None
    if new_ip:
        try:
            loc = get_ip_location(new_ip) or {"country": "Unknown", "flag": "🌐"}
        except Exception:
            loc = {"country": "Unknown", "flag": "🌐"}
        try:
            log_ip_rotation_to_db(
                new_ip, loc.get("country", "Unknown"), loc.get("flag", "🌐"),
                time.strftime("%Y-%m-%d %H:%M:%S"), "Manual next node",
            )
        except Exception as e:
            log.debug(f"rotate log failed: {e}")
    await asyncio.to_thread(_refresh_egress_cache)
    proxies = get_next_outbound_proxy()
    return {"status": "ok", "current_proxy": proxies["https"] if proxies else None,
            "verified_ip": new_ip}


@app.post("/api/egress/select")
async def select_egress_node(payload: dict = None):
    """Pin the egress directly to a specific pool node by index (one click =
    switch to that node, no round-robin stepping). Selecting the residential
    node forces residential mode; selecting a xray node pins xray-only so it
    stays put until you change it."""
    global _proxy_index, _xray_fail_streak, egress_mode, pinned_index
    idx = (payload or {}).get("index")
    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(_proxy_nodes):
        raise HTTPException(status_code=400, detail="index out of range")
    node = _proxy_nodes[idx]
    with _proxy_lock:
        _proxy_index = idx
        _xray_fail_streak = 0
        pinned_index = idx
        if node.source == "residential":
            egress_mode = "residential"
        else:
            egress_mode = "xray"
    bump_egress_generation()
    await asyncio.to_thread(_refresh_egress_cache)
    proxies = get_next_outbound_proxy()
    return {"status": "ok", "index": idx, "selected": node.url,
            "mode": egress_mode, "pinned": True,
            "current_proxy": proxies["https"] if proxies else None}


@app.post("/api/residential/rotate")
async def residential_rotate():
    """Use the residential proxy ONCE to obtain a fresh rotating IP.

    The webshare proxy is in Rotating mode: every new connection gets a new
    IP. This endpoint makes one request THROUGH the residential proxy,
    captures the new IP, logs it to the rotation history and returns it —
    so the dashboard button "用住宅代理换 IP" works without routing
    business traffic through residential."""
    global proxy_rotation_count
    residential = [n for n in _proxy_nodes if n.source == "residential"]
    if not residential:
        raise HTTPException(status_code=503, detail="No residential proxy configured")
    proxies = {"http": residential[0].url, "https": residential[0].url}
    new_ip = await asyncio.to_thread(verify_ip_via_proxy, proxies)
    if not new_ip:
        raise HTTPException(status_code=503, detail="Residential proxy unreachable")
    try:
        loc = get_ip_location(new_ip) or {"country": "Unknown", "flag": "🌐"}
    except Exception:
        loc = {"country": "Unknown", "flag": "🌐"}
    try:
        log_ip_rotation_to_db(
            new_ip, loc.get("country", "Unknown"), loc.get("flag", "🌐"),
            time.strftime("%Y-%m-%d %H:%M:%S"), "Residential rotate (new IP)",
        )
    except Exception as e:
        log.debug(f"rotate log failed: {e}")
    with _proxy_rotation_lock:
        proxy_rotation_count += 1
    bump_egress_generation()
    await asyncio.to_thread(_refresh_egress_cache)
    return {"status": "success", "verified_ip": new_ip, "country": loc.get("country"),
            "flag": loc.get("flag")}


@app.post("/api/proxy/probe")
async def proxy_probe():
    """Force an immediate health probe of all nodes and return fresh scores."""
    await asyncio.to_thread(run_probe_now)
    return {"health": get_proxy_health(), "mode": egress_mode}


@app.post("/api/egress/static")
async def toggle_static_node_mode(payload: dict = None):
    """Toggle static node mode: when enabled, ALL requests use pinned_index
    (no rotation, for unstable airport nodes). Requires pinned_index to be set.
    POST {"enable": true, "index": N} to enable + pin node N.
    POST {"enable": false} to disable and return to normal rotation."""
    global static_node_mode, pinned_index
    enable = (payload or {}).get("enable", False)
    idx = (payload or {}).get("index")
    if enable:
        if idx is not None:
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(_proxy_nodes):
                raise HTTPException(status_code=400, detail="index out of range")
            with _proxy_lock:
                pinned_index = idx
                static_node_mode = True
            bump_egress_generation()
            await asyncio.to_thread(_refresh_egress_cache)
            return {"status": "enabled", "static_node_mode": True, "pinned_index": pinned_index,
                    "node": _proxy_nodes[pinned_index].url.split("@")[-1][:50]}
        elif pinned_index is not None:
            with _proxy_lock:
                static_node_mode = True
            return {"status": "enabled", "static_node_mode": True, "pinned_index": pinned_index,
                    "node": _proxy_nodes[pinned_index].url.split("@")[-1][:50]}
        else:
            raise HTTPException(status_code=400, detail="pinned_index not set; provide index or pin a node first")
    else:
        with _proxy_lock:
            static_node_mode = False
        return {"status": "disabled", "static_node_mode": False}


@app.post("/api/proxy/test")
async def proxy_test(payload: dict = None):
    """Connectivity test through each proxy (or a single one via {"index": N}).
    Returns per-node OK / egress IP / latency / error."""
    idx = (payload or {}).get("index")
    with _proxy_lock:
        nodes = list(_proxy_nodes)
    if isinstance(idx, int) and 0 <= idx < len(nodes):
        targets = [nodes[idx]]
    else:
        targets = nodes

    def test_one(node: ProxyNode) -> dict:
        start = time.time()
        try:
            r = _proxied_get(
                "https://api.ipify.org?format=json",
                {"http": node.url, "https": node.url},
                PROBE_TIMEOUT,
            )
            if r.status_code == 200:
                return {"url": node.url, "source": node.source, "ok": True,
                        "ip": r.json().get("ip"), "latency_ms": round((time.time() - start) * 1000, 1),
                        "error": None}
            return {"url": node.url, "source": node.source, "ok": False,
                    "ip": None, "latency_ms": round((time.time() - start) * 1000, 1),
                    "error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"url": node.url, "source": node.source, "ok": False,
                    "ip": None, "latency_ms": round((time.time() - start) * 1000, 1),
                    "error": str(e)[:160]}

    results = await asyncio.gather(*[asyncio.to_thread(test_one, n) for n in targets])
    return {"results": list(results), "mode": egress_mode}


@app.get("/api/conversations")
async def get_conversations():
    """Return list of tracked conversations with statistics."""
    with _conversation_tracker_lock:
        conversations = sorted(
            _conversation_tracker.values(),
            key=lambda c: c["last_seen"],
            reverse=True
        )[:20]  # Recent 20
        return {"conversations": conversations}


@app.get("/api/conversations/{conv_id}")
async def get_conversation_detail(conv_id: str):
    """Return detailed info for a specific conversation."""
    with _conversation_tracker_lock:
        conv = _conversation_tracker.get(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return conv


@app.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    """Clear a conversation record."""
    with _conversation_tracker_lock:
        if conv_id in _conversation_tracker:
            del _conversation_tracker[conv_id]
        _rate_limited_conversations.discard(conv_id)
        return {"status": "deleted", "id": conv_id}


# -----------------------------------------------------------------------------
# Affinity-domain / quarantine observability + control (Sections 7, 8, 24)
# -----------------------------------------------------------------------------
@app.get("/api/affinity/quarantine")
async def get_affinity_quarantine():
    """List all Direct IP quarantine states (persisted in affinity.db)."""
    return {
        "quarantined_ip_count": affinity_quarantine.quarantined_count(),
        "states": affinity_quarantine.all_states(),
    }


@app.get("/api/affinity/sessions")
async def get_affinity_sessions():
    """Snapshot the per-session affinity registry (logical id, epochs,
    generations, taint state)."""
    out = []
    with affinity_registry._lock:
        for st in affinity_registry._sessions.values():
            out.append({
                "logical_session_id": st.logical_session_id,
                "id_source": st.id_source,
                "egress_generation": st.egress_generation,
                "affinity_epoch": st.upstream_affinity_epoch,
                "content_generation": st.content_generation,
                "client_instance_generation": st.client_instance_generation,
                "affinity_state": st.affinity_state,
                "content_state": st.content_state,
                "observed_device_signal_hash": st.observed_device_signal_hash,
            })
    return {"sessions": out, "current_egress_generation": egress_generation,
            "client_instance_generation": _client_instance_gen["value"]}


@app.post("/api/affinity/probe")
async def post_affinity_probe(payload: dict = None):
    """Section 20: run a REAL low-cost business-path probe through the Direct
    egress and advance the quarantine state machine with the observed result.

    Body: {"ip": "..."} (real probe) or {"ip": "...", "force_result": true|false}
    (operator override for testing the state machine). A 2xx business probe
    moves QUARANTINED_12H/24H -> CANDIDATE; failure extends the window."""
    ip = (payload or {}).get("ip")
    force_result = (payload or {}).get("force_result")
    if not ip:
        raise HTTPException(status_code=400, detail="ip required")
    if force_result is not None:
        stage = affinity_quarantine.probe(ip, bool(force_result))
        return {"ip": ip, "quarantine_stage": stage.value, "usable": affinity_quarantine.is_usable(ip),
                "transport_ok": None, "business_ok": bool(force_result), "http_status": None, "forced": True}
    transport_ok, business_ok, http_status = await asyncio.to_thread(run_direct_ip_probe, ip)
    stage = affinity_quarantine.probe(ip, business_ok)
    return {"ip": ip, "quarantine_stage": stage.value, "usable": affinity_quarantine.is_usable(ip),
            "transport_ok": transport_ok, "business_ok": business_ok, "http_status": http_status, "forced": False}


@app.post("/api/affinity/rotate-direct")
async def post_affinity_rotate_direct():
    """Manually trigger a Direct (WARP) egress rotation. P0-1: goes through the
    SAME global transition lock as recovery (manual_rotate), so the egress
    generation / quarantine state can never diverge from the real WARP egress."""
    if affinity_recovery is None:
        return JSONResponse(status_code=503, content={"error": {"message": "Recovery engine not initialized.", "type": "direct_recovery_failed", "code": 503}})
    result = await asyncio.to_thread(affinity_recovery.manual_rotate)
    return {"status": "success" if result.success else "failed", "verified_ip": result.new_ip,
            "old_ip": result.old_ip, "egress_generation": result.new_egress_generation,
            "reason": result.reason}


@app.post("/api/affinity/audit")
async def post_affinity_audit(payload: dict = None):
    """Audit how the OpenCode session propagates and classify its affinity
    signals (Section 4, 5, 14). Body: {"headers": {...}, "egress_ip": "1.2.3.4"}."""
    headers = (payload or {}).get("headers", {}) or {}
    egress_ip = (payload or {}).get("egress_ip")
    return {
        "session_propagation": aff.audit_session_propagation(headers),
        "affinity_signals": aff.classify_affinity_signals(headers),
        "observed_device_signal_hash": aff.observed_device_signal_hash(headers, egress_ip),
    }




@app.post("/api/forge-strategy")
async def set_forge_strategy(payload: dict = None):
    """Set the 429 recovery forge strategy (drop_history / compress_context)."""
    global FORGE_STRATEGY, FORGE_NEW_ON_429
    strategy = (payload or {}).get("strategy", "drop_history")
    enable = (payload or {}).get("enable", True)
    if strategy not in ("drop_history", "compress_context"):
        raise HTTPException(status_code=400, detail="Invalid strategy")
    FORGE_STRATEGY = strategy
    FORGE_NEW_ON_429 = enable
    return {"forge_enabled": FORGE_NEW_ON_429, "strategy": FORGE_STRATEGY}


@app.get("/api/forge-strategy")
async def get_forge_strategy():
    """Return the current 429 recovery forge strategy state."""
    return {"forge_enabled": FORGE_NEW_ON_429, "strategy": FORGE_STRATEGY}


@app.get("/api/rate-limit/status")
async def get_rate_limit_status():
    """Return current rate-limit cooldown status by reading the flag file.
    Returns: {"active": bool, "type": str, "retry_seconds": int, "ts": float,
              "remaining_seconds": float} or {"active": false} if no cooldown."""
    try:
        data_dir = Path(os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db")).parent
        flag = data_dir / "rate_limit_flag.json"
        if not flag.exists():
            return {"active": False}
        data = json.loads(flag.read_text(encoding="utf-8"))
        ts = data.get("ts", time.time())
        retry_seconds = data.get("retry_seconds", 0)
        remaining = max(0, (ts + retry_seconds) - time.time())
        return {
            "active": remaining > 0,
            "type": data.get("type", "unknown"),
            "model": data.get("model", "unknown"),
            "retry_seconds": retry_seconds,
            "ts": ts,
            "remaining_seconds": remaining,
            "expires_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts + retry_seconds)),
        }
    except Exception as e:
        log.error("Failed to read rate-limit status: %s", e)
        return {"active": False, "error": str(e)}


@app.post("/api/rate-limit/clear")
async def clear_rate_limit():
    """Manually clear the rate-limit cooldown flag (e.g., after recharge/quota reset).
    Returns: {"status": "cleared"} or {"status": "not_found"}."""
    try:
        data_dir = Path(os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db")).parent
        flag = data_dir / "rate_limit_flag.json"
        if flag.exists():
            flag.unlink()
            log.info("Rate-limit cooldown flag manually cleared")
            return {"status": "cleared"}
        return {"status": "not_found"}
    except Exception as e:
        log.error("Failed to clear rate-limit flag: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/metrics")
async def get_metrics():
    uptime = int(time.time() - metrics["start_time"])

    # Always ensure full historical stats from SQLite DB are included
    db_usage = load_metrics_from_db()
    for m_name, m_data in db_usage.items():
        if m_name not in model_usage_stats:
            model_usage_stats[m_name] = m_data
        else:
            # Sync highest values or keep memory in sync with DB
            model_usage_stats[m_name]["requests"] = max(model_usage_stats[m_name]["requests"], m_data["requests"])
            model_usage_stats[m_name]["prompt_tokens"] = max(model_usage_stats[m_name]["prompt_tokens"], m_data["prompt_tokens"])
            model_usage_stats[m_name]["completion_tokens"] = max(model_usage_stats[m_name]["completion_tokens"], m_data["completion_tokens"])
            model_usage_stats[m_name]["total_tokens"] = max(model_usage_stats[m_name]["total_tokens"], m_data["total_tokens"])
            model_usage_stats[m_name]["estimated_cost_usd"] = max(model_usage_stats[m_name]["estimated_cost_usd"], m_data["estimated_cost_usd"])

    # Read egress metadata from the background cache (no per-request external calls)
    cache = get_cached_egress()
    rotator_ip = cache["ip"]
    rotator_location = cache["location"]
    rotator_rotations = proxy_rotation_count

    # IP Rotation Log: real proxy rotations we recorded (not the dead WARP
    # rotator's history, which is stale/broken on this host).
    rotator_history = load_ip_history_from_db()

    if not rotator_location:
        rotator_location = {"country": "Unknown", "flag": "🌐"}

    # Proxy pool live status (custom outbound proxies configured via proxies.txt / PROXY_LIST)
    proxy_pool_info = {
        "configured": len(_proxy_nodes),
        "rotation_interval": PROXY_ROTATION_INTERVAL,
        "current_index": _proxy_index,
        "current_proxy": _proxy_nodes[_proxy_index % len(_proxy_nodes)].url if _proxy_nodes else None,
        "proxies": [n.url for n in _proxy_nodes] if _proxy_nodes else [],
        "health": get_proxy_health(),
    }

    return {
        "uptime_seconds": uptime,
        "verified_public_ip": rotator_ip,
        "residential_egress_ip": cache.get("residential_ip"),
        "residential_egress_location": cache.get("residential_location"),
        "recent_rate_limit": read_rate_limit_flag(),
        "rate_limit_events": load_rate_limit_events(10),
        "egress_verification_scope": "shared proxy and WARP network namespace",
        "location": rotator_location,
        "total_rotations": rotator_rotations,
        "metrics": metrics,
        "active_flows": active_flows_count,
        "discovered_models": discovered_models,
        "model_usage": model_usage_stats,
        "ip_history": rotator_history,
        "egress_mode": egress_mode,
        "pinned_index": pinned_index,
        "static_node_mode": static_node_mode,
        "egress_generation": egress_generation,
        "proxy_rotation_count": proxy_rotation_count,
        "warp_quality": dict(warp_quality_stats),
        "dual_warp": dict(_dual_warp),
        "rotation_in_progress": _rotation_in_progress.is_set(),
        "proxy_pool": proxy_pool_info,
        # Affinity-domain / quarantine observability (Sections 7, 8, 24)
        "affinity": {
            "client_instance_generation": _client_instance_gen["value"],
            "quarantined_ip_count": affinity_quarantine.quarantined_count(),
            "direct_quarantine_states": affinity_quarantine.all_states(),
            "active_sessions": [
                {
                    "logical_session_id": st.logical_session_id,
                    "id_source": st.id_source,
                    "egress_generation": st.egress_generation,
                    "affinity_epoch": st.upstream_affinity_epoch,
                    "content_generation": st.content_generation,
                    "client_instance_generation": st.client_instance_generation,
                    "affinity_state": st.affinity_state,
                    "content_state": st.content_state,
                }
                for st in list(affinity_registry._sessions.values())
            ],
            "recovery_engine_ready": affinity_recovery is not None,
            "residential_meter": residential_meter.snapshot(),
            "residential_budget_exceeded": residential_meter.over_budget(),
        },
    }

@app.get("/health")
async def health():
    ip = get_cached_egress()["ip"]
    prom_warp_health.set(1 if ip and ip != "Disconnected" else 0)
    db_ok = False
    try:
        _db_execute("SELECT 1")
        db_ok = True
    except Exception:
        pass
    return {
        "status": "healthy" if db_ok else "degraded",
        "database": "connected" if db_ok else "unreachable",
        "uptime_seconds": int(time.time() - metrics["start_time"]),
        "active_flows": active_flows_count,
        "total_rotations": rotation_count,
        "warp_quality": dict(warp_quality_stats),
    }

@app.get("/v1/models")
async def list_models():
    with _discovery_lock:
        return {
            "object": "list",
            "data": [
                {
                    "id": m["id"],
                    "object": "model",
                    "created": 1700000000,
                    "owned_by": "opencode"
                }
                for m in discovered_models
            ]
        }

@app.post("/v1/chat/completions")
async def chat_completions(raw_request: Request):
    metrics["total_requests"] += 1
    prom_requests_total.labels(model="chat", endpoint="chat_completions").inc()
    await wait_for_rotation_drain()

    request_id = uuid.uuid4().hex[:12]
    start_time = time.time()
    try:
        payload = await raw_request.json()
    except Exception:
        payload = {}

    current_model = payload.get("model", "deepseek-v4-flash-free")
    is_stream = payload.get("stream", False)
    log.info(f"[{request_id}] Received request for model '{current_model}' (Stream: {is_stream} | Has Tools: {'tools' in payload})")
    # DEBUG: log the actual request shape from the OpenCode client so we can
    # correctly distinguish new-conversation vs continuation requests.
    try:
        _xoc = {k: v for k, v in raw_request.headers.items() if k.lower().startswith("x-opencode-")}
        _msg_roles = [m.get("role") for m in (payload.get("messages") or [])]
        _msg_keys = sorted(set().union(*[set(m.keys()) for m in (payload.get("messages") or [])])) if payload.get("messages") else []
        _top_keys = sorted(payload.keys())
        log.info(f"[{request_id}] SHAPE x-opencode={list(_xoc.keys())} session={_xoc.get('x-opencode-session','')[:40]} msg_roles={_msg_roles} msg_keys={_msg_keys} top_keys={_top_keys}")
    except Exception:
        pass

    # Extract conversation ID for tracking
    conv_id = extract_conversation_id(dict(raw_request.headers), payload)
    conv_name = get_conversation_name(payload)

    # --- Egress intent -------------------------------------------------------
    # RULE A: a NEW_SESSION first request uses residential ONLY; a continuation
    # (every later request of the same session) uses Direct (container/WARP).
    # should_force_residential() returns True exactly once per (session/subagent)
    # identity and marks it seen, so we capture it ONCE here and keep it stable
    # for the whole retry loop. This removes the old residential<->direct
    # ping-pong entirely (Section 17).
    force_residential_request = should_force_residential(
        headers=dict(raw_request.headers), payload=payload
    )
    id_source = "x-opencode-session" if _extract_session_id(dict(raw_request.headers)) else None
    if not affinity_registry.get(conv_id):
        affinity_registry.set_canonical(conv_id, payload)
    log.info(
        f"[{request_id}] egress_intent={'residential(new-session)' if force_residential_request else 'direct(continuation)'} session={conv_id[:20]}"
    )
    # Section 23: hard budget gate for NEW_SESSION residential spend.
    if force_residential_request:
        budget_reason = residential_meter.over_budget()
        if budget_reason:
            return JSONResponse(status_code=503, content={"error": {"message": f"Residential budget exhausted ({budget_reason}).", "type": "residential_budget_exhausted", "code": 503}})

    headers = get_realistic_headers()
    for k, v in raw_request.headers.items():
        if k.lower().startswith("x-opencode-"):
            headers[k] = v

    for attempt in range(1, MAX_RETRIES_ON_429 + 1):
        session_cm = None
        try:
            await asyncio.sleep(random.uniform(0.1, 0.3))
            # NEW_SESSION -> residential only; continuation -> airport pool,
            # rotating across free airport nodes (WARP/direct only if the pool
            # is empty). No cross-fallback (RULE A / Section 17).
            if force_residential_request:
                residential = [n for n in _proxy_nodes if n.source == "residential"]
                proxies = {"http": residential[0].url, "https": residential[0].url} if residential else None
            else:
                proxies = _pick_airport_proxy()
            request_generation = egress_generation
            # P0-2/P0-3: freeze the egress snapshot BEFORE sending, and ensure a
            # direct session is not tainted/stale (rebase + rewrite if needed).
            snapshot = capture_egress_snapshot(force_residential_request, conv_id)
            if not force_residential_request and affinity_recovery is not None:
                try:
                    ready = affinity_recovery.ensure_ready(conv_id, snapshot, id_source)
                    if not ready:
                        payload, _ = aff.rewrite_conversation_for_affinity_recovery(
                            payload, AFFINITY_REWRITE_STRATEGY)
                        log.info("[%s] session tainted/stale -> rebased to gen %s, content rewritten",
                                 request_id, egress_generation)
                except Exception as exc:
                    log.debug("[%s] ensure_ready skipped: %s", request_id, exc)
            proxy_label = (proxies["https"].split("@")[-1] if proxies else "direct")
            _assert_egress_policy(force_residential_request, proxies)  # RULE A production guard  # mask credentials
            _assert_egress_policy(force_residential_request, proxies)  # RULE A production guard
            current_ip = _proxy_display_ip(proxies)
            if current_ip is None:
                # Fallback: derive host from URL (skip credentials, port, path)
                host = proxy_label.split("/")[0] if proxy_label != "direct" else "direct"
                current_ip = host.split(":")[0] if host != "direct" else "direct"
            
            if is_stream:
                session = create_fresh_session(True)
            else:
                session_cm = session_for("chat", request_generation)
                session = session_cm.__enter__()
            log.debug(f"[{request_id}] gen={request_generation} proxy={proxy_label} attempt={attempt} model={current_model}")
            try:
                response = await asyncio.to_thread(
                    session.post,
                    TARGET_ZEN_URL,
                    json=payload,
                    headers=headers,
                    impersonate="chrome124",
                    stream=is_stream,
                    proxies=proxies,
                    timeout=STREAM_TIMEOUT if is_stream else 180
                )
                log_upstream_response(response, current_model, "chat_completions", attempt, proxies is not None)

                if response.status_code == 429:
                    metrics["rate_limited_requests"] += 1
                    prom_requests_rate_limited.labels(model=current_model).inc()
                    # Track 429 for this conversation
                    track_conversation_request(conv_id, conv_name, current_ip, {"prompt": 0, "completion": 0}, status="rate_limited")
                    action, delay = decide_429_recovery(
                        response, current_model, attempt, force_residential_request,
                        conv_id, id_source, dict(raw_request.headers),
                    )
                    if action == RECOVERY_GIVEUP:
                        return upstream_rate_limit_response(response, current_model)
                    if action == RECOVERY_ADVANCE:
                        # quota on an airport node: advance to the next airport
                        # node (new egress IP = fresh quota) and retry.
                        force_advance_outbound_proxy()
                        record_proxy_failure(proxies["https"] if proxies else None)
                        log.info("[%s] Airport quota 429 -> advanced to next node (attempt %s/%s)",
                                 request_id, attempt, MAX_RETRIES_ON_429)
                        continue
                    if action == RECOVERY_RESIDENTIAL:
                        # NEW_SESSION residential 429 -> residential recovery ONLY.
                        residential_meter.record_request(failed=True, recovery=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            log.error("[%s] Residential recovery exhausted for '%s'.", request_id, current_model)
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        await asyncio.sleep(delay)
                        continue
                    # DIRECT 429 -> full affinity-domain recovery (Section 6/13).
                    if affinity_recovery is None:
                        return JSONResponse(status_code=503, content={"error": {"message": "Recovery engine not initialized.", "type": "direct_recovery_failed", "code": 503}})
                    result = await run_direct_recovery_async(snapshot, conv_id, id_source, dict(raw_request.headers))
                    if not result.success:
                        log.error("[%s] Direct affinity recovery failed for '%s': %s", request_id, current_model, result.reason)
                        return JSONResponse(status_code=503, content={"error": {"message": f"Direct affinity recovery failed ({result.reason}).", "type": "direct_recovery_failed", "code": 503}})
                    # Apply the new outbound content generation (rewrite) and
                    # continue on the freshly rotated clean affinity generation.
                    payload, _ = aff.rewrite_conversation_for_affinity_recovery(payload, AFFINITY_REWRITE_STRATEGY)
                    log.info("[%s] Direct affinity recovery OK: ip %s->%s epoch %s->%s gen %s->%s",
                             request_id, result.old_ip, result.new_ip, result.old_affinity_epoch,
                             result.new_affinity_epoch, result.old_egress_generation, result.new_egress_generation)
                    await asyncio.sleep(delay)
                    continue

                if response.status_code >= 500:
                    record_proxy_failure(proxies["https"] if proxies else None)
                    if force_residential_request:
                        # Residential 5xx -> residential recovery, NOT direct.
                        residential_meter.record_request(failed=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after 5xx recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        delay = 0.5
                        log.warning("Upstream HTTP %s for '%s' via residential; residential recovery (no direct fallback).", response.status_code, current_model)
                    else:
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        log.warning("Upstream HTTP %s for '%s' (direct); retrying in %.2fs.", response.status_code, current_model, delay)
                    await asyncio.sleep(delay)
                    continue

                record_proxy_success(proxies["https"] if proxies else None)
                if force_residential_request:
                    residential_meter.record_request(bytes_up=max(0, len(json.dumps(payload, ensure_ascii=False))))
                else:
                    _confirm_direct_ip_success(snapshot)  # C3 (P0-2): promote using the request's own snapshot

                metrics["successful_requests"] += 1
                prom_requests_success.labels(model=current_model).inc()
                prom_request_duration.labels(model=current_model, endpoint="chat_completions").observe(time.time() - start_time)
                log.debug(f"[{request_id}] success gen={request_generation} proxy={proxy_label} model={current_model}")

                if is_stream:
                    try:
                        # Track conversation (estimate tokens for streaming)
                        track_conversation_request(conv_id, conv_name, current_ip, {"prompt": 100, "completion": 150}, status="active")
                        # Section 21: pre-pull the first chunk BEFORE committing
                        # to StreamingResponse so empty/truncated streams can be
                        # retried; once committed, failures are never replayed.
                        committed = await _prepare_stream(stream_response(response, current_model, session=session))
                        metrics["successful_requests"] += 1
                        prom_requests_success.labels(model=current_model).inc()
                        prom_request_duration.labels(model=current_model, endpoint="chat_completions").observe(time.time() - start_time)
                        track_token_usage(current_model, prompt_tokens=100, completion_tokens=150)
                        return StreamingResponse(
                            committed,
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
                        )
                    except EmptyStreamError:
                        log.warning("Empty stream for '%s'; retrying (%s/%s).", current_model, attempt, MAX_RETRIES_ON_429)
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        await asyncio.sleep(delay)
                        continue
                else:
                    with FlowContext():
                        try:
                            res_json = await asyncio.to_thread(response.json)
                            usage = res_json.get("usage", {})
                            tokens = {
                                "prompt": usage.get("prompt_tokens", DEFAULT_PROMPT_TOKENS),
                                "completion": usage.get("completion_tokens", DEFAULT_COMPLETION_TOKENS)
                            }
                            # Track conversation with actual tokens
                            track_conversation_request(conv_id, conv_name, current_ip, tokens, status="active")
                            track_token_usage(current_model, prompt_tokens=tokens.get("prompt", 0), completion_tokens=tokens.get("completion", 0))
                            return JSONResponse(content=res_json)
                        except Exception:
                            tokens = {"prompt": DEFAULT_PROMPT_TOKENS, "completion": DEFAULT_COMPLETION_TOKENS}
                            track_conversation_request(conv_id, conv_name, current_ip, tokens, status="active")
                            track_token_usage(current_model, prompt_tokens=tokens.get("prompt", 0), completion_tokens=tokens.get("completion", 0))
                            return {
                                "id": f"chatcmpl-zen-resp-{int(time.time())}",
                                "object": "chat.completion",
                                "created": int(time.time()),
                                "model": current_model,
                                "choices": [{"index": 0, "message": {"role": "assistant", "content": response.text}, "finish_reason": "stop"}]
                            }
            finally:
                if session_cm is not None:
                    session_cm.__exit__(None, None, None)
        except Exception as e:
            record_proxy_failure(proxies["https"] if proxies else None)
            log.error(f"[{request_id}] [Attempt {attempt}/{MAX_RETRIES_ON_429}] Connection error for model '{current_model}': {type(e).__name__}: {e}")
            if attempt < MAX_RETRIES_ON_429:
                await asyncio.sleep(min(2 ** attempt, BACKOFF_CAP))
            continue

    log.error(f"[{request_id}] All {MAX_RETRIES_ON_429} attempts exhausted for model '{current_model}'. Returning 503.")
    return JSONResponse(
        status_code=503,
        content={"error": {"message": f"Upstream unavailable after {MAX_RETRIES_ON_429} attempts. Please retry.", "type": "upstream_error", "code": 503}},
        headers={"Retry-After": "10"}
    )

# -----------------------------------------------------------------------------
# Anthropic API Compatibility Endpoint (/v1/messages)
# -----------------------------------------------------------------------------
@app.post("/v1/messages")
async def anthropic_messages(raw_request: Request):
    metrics["total_requests"] += 1
    prom_requests_total.labels(model="messages", endpoint="anthropic_messages").inc()
    await wait_for_rotation_drain()

    request_id = uuid.uuid4().hex[:12]
    start_time = time.time()
    try:
        body = await raw_request.json()
    except Exception:
        body = {}

    model_name = body.get("model", "deepseek-v4-flash-free")
    is_stream = body.get("stream", False)
    log.info(f"[{request_id}] Received Anthropic-format request for model '{model_name}' (Stream: {is_stream})")

    # Egress intent (RULE A / Section 17): NEW_SESSION -> residential only,
    # continuation -> direct only. Capture once; no cross-fallback.
    force_residential_request = should_force_residential(
        headers=dict(raw_request.headers), payload=body
    )
    conv_id = extract_conversation_id(dict(raw_request.headers), body)
    id_source = "x-opencode-session" if _extract_session_id(dict(raw_request.headers)) else None
    if not affinity_registry.get(conv_id):
        affinity_registry.set_canonical(conv_id, body)
    log.info(f"[{request_id}] egress_intent={'residential(new-session)' if force_residential_request else 'direct(continuation)'} session={conv_id[:20]}")
    # Section 23: hard budget gate for NEW_SESSION residential spend.
    if force_residential_request:
        budget_reason = residential_meter.over_budget()
        if budget_reason:
            return JSONResponse(status_code=503, content={"error": {"message": f"Residential budget exhausted ({budget_reason}).", "type": "residential_budget_exhausted", "code": 503}})

    client_api_key = raw_request.headers.get("x-api-key") or ""
    if not client_api_key:
        auth = raw_request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            client_api_key = auth[7:]

    headers = get_realistic_headers()
    headers["x-api-key"] = client_api_key or "public"

    for k, v in raw_request.headers.items():
        kl = k.lower()
        if kl.startswith("x-opencode-") or kl.startswith("anthropic-"):
            headers[k] = v

    for attempt in range(1, MAX_RETRIES_ON_429 + 1):
        session_cm = None
        try:
            await asyncio.sleep(random.uniform(0.1, 0.3))
            if force_residential_request:
                residential = [n for n in _proxy_nodes if n.source == "residential"]
                proxies = {"http": residential[0].url, "https": residential[0].url} if residential else None
            else:
                proxies = _pick_airport_proxy()
            request_generation = egress_generation
            # P0-2/P0-3: freeze the egress snapshot BEFORE sending, and ensure a
            # direct session is not tainted/stale (rebase + rewrite if needed).
            snapshot = capture_egress_snapshot(force_residential_request, conv_id)
            if not force_residential_request and affinity_recovery is not None:
                try:
                    ready = affinity_recovery.ensure_ready(conv_id, snapshot, id_source)
                    if not ready:
                        body, _ = aff.rewrite_conversation_for_affinity_recovery(
                            body, AFFINITY_REWRITE_STRATEGY)
                        log.info("[%s] session tainted/stale -> rebased to gen %s, content rewritten",
                                 request_id, egress_generation)
                except Exception as exc:
                    log.debug("[%s] ensure_ready skipped: %s", request_id, exc)
            proxy_label = (proxies["https"].split("@")[-1] if proxies else "direct")
            _assert_egress_policy(force_residential_request, proxies)  # RULE A production guard
            if is_stream:
                session = create_fresh_session(True)
            else:
                session_cm = session_for("anthropic", request_generation)
                session = session_cm.__enter__()
            log.debug(f"[{request_id}] gen={request_generation} proxy={proxy_label} attempt={attempt} model={model_name}")
            try:
                response = await asyncio.to_thread(
                    session.post,
                    TARGET_ZEN_ANTHROPIC_URL,
                    json=body,
                    headers=headers,
                    impersonate="chrome124",
                    stream=is_stream,
                    proxies=proxies,
                    timeout=STREAM_TIMEOUT if is_stream else 180,
                )
                log_upstream_response(response, model_name, "messages", attempt, proxies is not None)

                if response.status_code == 429:
                    metrics["rate_limited_requests"] += 1
                    prom_requests_rate_limited.labels(model=model_name).inc()
                    action, delay = decide_429_recovery(
                        response, model_name, attempt, force_residential_request,
                        conv_id, id_source, dict(raw_request.headers),
                    )
                    if action == RECOVERY_GIVEUP:
                        return upstream_rate_limit_response(response, model_name)
                    if action == RECOVERY_ADVANCE:
                        force_advance_outbound_proxy()
                        record_proxy_failure(proxies["https"] if proxies else None)
                        log.info("[%s] Airport quota 429 -> advanced to next node (attempt %s/%s)",
                                 request_id, attempt, MAX_RETRIES_ON_429)
                        continue
                    if action == RECOVERY_RESIDENTIAL:
                        residential_meter.record_request(failed=True, recovery=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        await asyncio.sleep(delay)
                        continue
                    if affinity_recovery is None:
                        return JSONResponse(status_code=503, content={"error": {"message": "Recovery engine not initialized.", "type": "direct_recovery_failed", "code": 503}})
                    result = await run_direct_recovery_async(snapshot, conv_id, id_source, dict(raw_request.headers))
                    if not result.success:
                        return JSONResponse(status_code=503, content={"error": {"message": f"Direct affinity recovery failed ({result.reason}).", "type": "direct_recovery_failed", "code": 503}})
                    body, _ = aff.rewrite_conversation_for_affinity_recovery(body, AFFINITY_REWRITE_STRATEGY)
                    log.info("[%s] Direct affinity recovery OK: ip %s->%s epoch %s->%s gen %s->%s",
                             request_id, result.old_ip, result.new_ip, result.old_affinity_epoch,
                             result.new_affinity_epoch, result.old_egress_generation, result.new_egress_generation)
                    await asyncio.sleep(delay)
                    continue

                if response.status_code >= 500:
                    record_proxy_failure(proxies["https"] if proxies else None)
                    if force_residential_request:
                        residential_meter.record_request(failed=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after 5xx recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        delay = 0.5
                        log.warning("Upstream HTTP %s for '%s' via residential; residential recovery (no direct fallback).", response.status_code, model_name)
                    else:
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        log.warning("Upstream HTTP %s for '%s' (direct); retrying in %.2fs.", response.status_code, model_name, delay)
                    await asyncio.sleep(delay)
                    continue

                record_proxy_success(proxies["https"] if proxies else None)
                if force_residential_request:
                    residential_meter.record_request(bytes_up=max(0, len(json.dumps(body, ensure_ascii=False))))
                else:
                    _confirm_direct_ip_success(snapshot)  # C3 (P0-2): promote using the request's own snapshot
                metrics["successful_requests"] += 1
                prom_requests_success.labels(model=model_name).inc()
                prom_request_duration.labels(model=model_name, endpoint="anthropic_messages").observe(time.time() - start_time)
                log.debug(f"[{request_id}] success gen={request_generation} proxy={proxy_label} model={model_name}")

                if is_stream:
                    try:
                        committed = await _prepare_stream(stream_response(response, model_name, session=session))
                        return StreamingResponse(
                            committed,
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                        )
                    except EmptyStreamError:
                        log.warning("Empty stream for '%s'; retrying (%s/%s).", model_name, attempt, MAX_RETRIES_ON_429)
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        await asyncio.sleep(delay)
                        continue
                else:
                    with FlowContext():
                        try:
                            res_json = await asyncio.to_thread(response.json)
                            usage = res_json.get("usage", {})
                            track_token_usage(
                                model_name,
                                prompt_tokens=usage.get("input_tokens", DEFAULT_PROMPT_TOKENS),
                                completion_tokens=usage.get("output_tokens", DEFAULT_COMPLETION_TOKENS),
                            )
                            return JSONResponse(content=res_json)
                        except Exception:
                            track_token_usage(model_name, prompt_tokens=DEFAULT_PROMPT_TOKENS, completion_tokens=DEFAULT_COMPLETION_TOKENS)
                            return JSONResponse(content=response.text)
            finally:
                if session_cm is not None:
                    session_cm.__exit__(None, None, None)
        except Exception as e:
            record_proxy_failure(proxies["https"] if proxies else None)
            log.error(f"[{request_id}] [Attempt {attempt}/{MAX_RETRIES_ON_429}] Anthropic endpoint error for model '{model_name}': {type(e).__name__}: {e}")
            if attempt < MAX_RETRIES_ON_429:
                await asyncio.sleep(min(2 ** attempt, BACKOFF_CAP))
            continue

    log.error(f"[{request_id}] All {MAX_RETRIES_ON_429} attempts exhausted for Anthropic model '{model_name}'. Returning 503.")
    return JSONResponse(
        status_code=503,
        content={"error": {"message": f"Upstream unavailable after {MAX_RETRIES_ON_429} attempts. Please retry.", "type": "upstream_error", "code": 503}},
        headers={"Retry-After": "10"}
    )

@app.post("/v1/responses")
async def responses_endpoint(raw_request: Request):
    metrics["total_requests"] += 1
    prom_requests_total.labels(model="responses", endpoint="responses").inc()
    await wait_for_rotation_drain()

    request_id = uuid.uuid4().hex[:12]
    start_time = time.time()
    try:
        body = await raw_request.json()
    except Exception:
        body = {}

    model_name = body.get("model", "deepseek-v4-flash-free")
    is_stream = body.get("stream", False)
    log.info(f"[{request_id}] Received Responses API request for model '{model_name}' (Stream: {is_stream})")

    # Egress intent (RULE A / Section 17): NEW_SESSION -> residential only,
    # continuation -> direct only. Capture once; no cross-fallback.
    force_residential_request = should_force_residential(
        headers=dict(raw_request.headers), payload=body
    )
    conv_id = extract_conversation_id(dict(raw_request.headers), body)
    id_source = "x-opencode-session" if _extract_session_id(dict(raw_request.headers)) else None
    if not affinity_registry.get(conv_id):
        affinity_registry.set_canonical(conv_id, body)
    log.info(f"[{request_id}] egress_intent={'residential(new-session)' if force_residential_request else 'direct(continuation)'} session={conv_id[:20]}")
    # Section 23: hard budget gate for NEW_SESSION residential spend.
    if force_residential_request:
        budget_reason = residential_meter.over_budget()
        if budget_reason:
            return JSONResponse(status_code=503, content={"error": {"message": f"Residential budget exhausted ({budget_reason}).", "type": "residential_budget_exhausted", "code": 503}})

    headers = get_realistic_headers()
    for k, v in raw_request.headers.items():
        if k.lower().startswith("x-opencode-"):
            headers[k] = v

    for attempt in range(1, MAX_RETRIES_ON_429 + 1):
        session_cm = None
        try:
            await asyncio.sleep(random.uniform(0.1, 0.3))
            if force_residential_request:
                residential = [n for n in _proxy_nodes if n.source == "residential"]
                proxies = {"http": residential[0].url, "https": residential[0].url} if residential else None
            else:
                proxies = _pick_airport_proxy()
            request_generation = egress_generation
            # P0-2/P0-3: freeze the egress snapshot BEFORE sending, and ensure a
            # direct session is not tainted/stale (rebase + rewrite if needed).
            snapshot = capture_egress_snapshot(force_residential_request, conv_id)
            if not force_residential_request and affinity_recovery is not None:
                try:
                    ready = affinity_recovery.ensure_ready(conv_id, snapshot, id_source)
                    if not ready:
                        body, _ = aff.rewrite_conversation_for_affinity_recovery(
                            body, AFFINITY_REWRITE_STRATEGY)
                        log.info("[%s] session tainted/stale -> rebased to gen %s, content rewritten",
                                 request_id, egress_generation)
                except Exception as exc:
                    log.debug("[%s] ensure_ready skipped: %s", request_id, exc)
            proxy_label = (proxies["https"].split("@")[-1] if proxies else "direct")
            _assert_egress_policy(force_residential_request, proxies)  # RULE A production guard
            if is_stream:
                session = create_fresh_session(True)
            else:
                session_cm = session_for("responses", request_generation)
                session = session_cm.__enter__()
            log.debug(f"[{request_id}] gen={request_generation} proxy={proxy_label} attempt={attempt} model={model_name}")
            try:
                response = await asyncio.to_thread(
                    session.post,
                    TARGET_ZEN_RESPONSES_URL,
                    json=body,
                    headers=headers,
                    impersonate="chrome124",
                    stream=is_stream,
                    proxies=proxies,
                    timeout=STREAM_TIMEOUT if is_stream else 180,
                )
                log_upstream_response(response, model_name, "responses", attempt, proxies is not None)

                if response.status_code == 429:
                    metrics["rate_limited_requests"] += 1
                    prom_requests_rate_limited.labels(model=model_name).inc()
                    action, delay = decide_429_recovery(
                        response, model_name, attempt, force_residential_request,
                        conv_id, id_source, dict(raw_request.headers),
                    )
                    if action == RECOVERY_GIVEUP:
                        return upstream_rate_limit_response(response, model_name)
                    if action == RECOVERY_ADVANCE:
                        force_advance_outbound_proxy()
                        record_proxy_failure(proxies["https"] if proxies else None)
                        log.info("[%s] Airport quota 429 -> advanced to next node (attempt %s/%s)",
                                 request_id, attempt, MAX_RETRIES_ON_429)
                        continue
                    if action == RECOVERY_RESIDENTIAL:
                        residential_meter.record_request(failed=True, recovery=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        await asyncio.sleep(delay)
                        continue
                    if affinity_recovery is None:
                        return JSONResponse(status_code=503, content={"error": {"message": "Recovery engine not initialized.", "type": "direct_recovery_failed", "code": 503}})
                    result = await run_direct_recovery_async(snapshot, conv_id, id_source, dict(raw_request.headers))
                    if not result.success:
                        return JSONResponse(status_code=503, content={"error": {"message": f"Direct affinity recovery failed ({result.reason}).", "type": "direct_recovery_failed", "code": 503}})
                    body, _ = aff.rewrite_conversation_for_affinity_recovery(body, AFFINITY_REWRITE_STRATEGY)
                    log.info("[%s] Direct affinity recovery OK: ip %s->%s epoch %s->%s gen %s->%s",
                             request_id, result.old_ip, result.new_ip, result.old_affinity_epoch,
                             result.new_affinity_epoch, result.old_egress_generation, result.new_egress_generation)
                    await asyncio.sleep(delay)
                    continue

                if response.status_code >= 500:
                    record_proxy_failure(proxies["https"] if proxies else None)
                    if force_residential_request:
                        residential_meter.record_request(failed=True)
                        res = await asyncio.to_thread(aff.coordinate_residential_recovery, _rotate_residential_ip)
                        if not res.success:
                            return JSONResponse(status_code=503, content={"error": {"message": "Residential unavailable after 5xx recovery attempts.", "type": "residential_unavailable", "code": 503}})
                        delay = 0.5
                        log.warning("Upstream HTTP %s for '%s' via residential; residential recovery (no direct fallback).", response.status_code, model_name)
                    else:
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        log.warning("Upstream HTTP %s for '%s' (direct); retrying in %.2fs.", response.status_code, model_name, delay)
                    await asyncio.sleep(delay)
                    continue

                record_proxy_success(proxies["https"] if proxies else None)
                if force_residential_request:
                    residential_meter.record_request(bytes_up=max(0, len(json.dumps(body, ensure_ascii=False))))
                else:
                    _confirm_direct_ip_success(snapshot)  # C3 (P0-2): promote using the request's own snapshot
                metrics["successful_requests"] += 1
                prom_requests_success.labels(model=model_name).inc()
                prom_request_duration.labels(model=model_name, endpoint="responses").observe(time.time() - start_time)
                log.debug(f"[{request_id}] success gen={request_generation} proxy={proxy_label} model={model_name}")

                if is_stream:
                    try:
                        committed = await _prepare_stream(stream_response(response, model_name, session=session))
                        return StreamingResponse(
                            committed,
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                        )
                    except EmptyStreamError:
                        log.warning("Empty stream for '%s'; retrying (%s/%s).", model_name, attempt, MAX_RETRIES_ON_429)
                        delay = compute_backoff_delay(attempt, INITIAL_BACKOFF)
                        await asyncio.sleep(delay)
                        continue
                else:
                    with FlowContext():
                        try:
                            res_json = await asyncio.to_thread(response.json)
                            return JSONResponse(content=res_json)
                        except Exception:
                            return JSONResponse(content=response.text)
            finally:
                if session_cm is not None:
                    session_cm.__exit__(None, None, None)
        except Exception as e:
            record_proxy_failure(proxies["https"] if proxies else None)
            log.error(f"[{request_id}] [Attempt {attempt}/{MAX_RETRIES_ON_429}] Responses endpoint error for model '{model_name}': {type(e).__name__}: {e}")
            if attempt < MAX_RETRIES_ON_429:
                await asyncio.sleep(min(2 ** attempt, BACKOFF_CAP))
            continue

    log.error(f"[{request_id}] All {MAX_RETRIES_ON_429} attempts exhausted for Responses model '{model_name}'. Returning 503.")
    return JSONResponse(
        status_code=503,
        content={"error": {"message": f"Upstream unavailable after {MAX_RETRIES_ON_429} attempts. Please retry.", "type": "upstream_error", "code": 503}},
        headers={"Retry-After": "10"}
    )

# Global exception handler for standard error format
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.error(f"Unhandled error on {request.method} {request.url.path}: {exc}")
    return JSONResponse(
        status_code=500,
        content={"error": {"message": "Internal server error", "type": "internal_error", "code": 500}},
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"message": exc.detail, "type": "http_error", "code": exc.status_code}},
    )

if __name__ == "__main__":
    load_proxy_list()
    log.info(f"Starting OpenCode IP Proxy Server on {HOST}:{PORT}...")
    uvicorn.run(app, host=HOST, port=PORT)
