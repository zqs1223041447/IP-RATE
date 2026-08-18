"""Affinity-domain taint, Direct-IP quarantine and recovery state machine.

This module implements the refactored recovery model described in the
"OpenCode IP Rotator" redesign prompt. It is intentionally stdlib-only
(sqlite3 / threading / time / json / hashlib) so the entire state machine
is unit-testable without curl_cffi, fastapi or network access.

Key concepts (see redesign prompt):
  * DIRECT 429 == upstream *affinity domain* taint, NOT a content block and
    NOT a permanent IP burn.
  * Direct 429 -> QUARANTINE (12h, then 24h, then UNAVAILABLE). Never auto
    trust by time alone; a *probe* must confirm recovery.
  * A clean recovery requires FOUR coordinated dimension changes, not any
    single one:
        - new egress IP (egress_generation + 1)
        - new upstream_affinity_epoch (+1)
        - new client/transport generation (+1)
        - rewritten (outbound) content generation (+1)
    while the OpenCode *logical session id* stays stable.
  * Residential (NEW_SESSION) and Direct recovery are fully independent; the
    residential<->direct ping-pong is removed.
"""

import json
import logging
import os
import sqlite3
import threading
import time
import hashlib
import inspect
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger("affinity_state")


# ---------------------------------------------------------------------------
# Configuration (env-overridable, all with safe defaults)
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# Direct / WARP rotation limits (Section 9, 22)
DIRECT_ROTATION_MAX_ATTEMPTS = _env_int("DIRECT_ROTATION_MAX_ATTEMPTS", 6)
DIRECT_ROTATION_TOTAL_DEADLINE_MS = _env_int("DIRECT_ROTATION_TOTAL_DEADLINE_MS", 120_000)
DIRECT_ROTATION_BACKOFF_MS = _env_int("DIRECT_ROTATION_BACKOFF_MS", 2_000)

# Affinity reset / content rewrite limits (Section 22)
AFFINITY_RESET_MAX_ATTEMPTS = _env_int("AFFINITY_RESET_MAX_ATTEMPTS", 4)
MAX_CONTENT_GENERATIONS = _env_int("MAX_CONTENT_GENERATIONS", 3)
TOTAL_RECOVERY_DEADLINE_MS = _env_int("TOTAL_RECOVERY_DEADLINE_MS", 180_000)

# Quarantine windows (Section B)
QUARANTINE_12H_SECONDS = _env_float("QUARANTINE_12H_SECONDS", 12 * 3600)
QUARANTINE_24H_SECONDS = _env_float("QUARANTINE_24H_SECONDS", 24 * 3600)

DATA_DIR = os.environ.get("METRICS_DB_PATH", "/app/data/metrics.db")
AFFINITY_DB_PATH = os.environ.get("AFFINITY_DB_PATH", os.path.join(os.path.dirname(DATA_DIR), "affinity.db"))


# ---------------------------------------------------------------------------
# Quarantine stages (Section 7, 19)
# ---------------------------------------------------------------------------
class QuarantineStage(str, Enum):
    HEALTHY = "HEALTHY"
    QUARANTINED_12H = "QUARANTINED_12H"
    PROBING_12H = "PROBING_12H"
    QUARANTINED_24H = "QUARANTINED_24H"
    PROBING_24H = "PROBING_24H"
    CANDIDATE = "CANDIDATE"
    UNAVAILABLE = "UNAVAILABLE"


# Stages during which the IP must NOT be used for production traffic.
_BLOCKED_STAGES = {
    QuarantineStage.QUARANTINED_12H,
    QuarantineStage.PROBING_12H,
    QuarantineStage.QUARANTINED_24H,
    QuarantineStage.PROBING_24H,
    QuarantineStage.UNAVAILABLE,
}


# ---------------------------------------------------------------------------
# Direct IP quarantine (persistent, SQLite + WAL)  (Section 7, 8, 19)
# ---------------------------------------------------------------------------
class DirectIPQuarantine:
    """Persistent quarantine registry for Direct (WARP) public IPs.

    The table is the source of truth so container restarts keep already
    quarantined IPs isolated (Section 8) -- WARP reconnect would otherwise
    re-hand out the same IP and the system would "forget" its history.
    """

    def __init__(self, db_path: str = AFFINITY_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._conn()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS direct_ip_quarantine (
                        ip TEXT PRIMARY KEY,
                        first_429_at REAL,
                        last_429_at REAL,
                        quarantine_stage TEXT NOT NULL,
                        quarantine_until REAL,
                        probe_count INTEGER DEFAULT 0,
                        last_probe_at REAL,
                        last_probe_status TEXT,
                        associated_generation INTEGER DEFAULT 0,
                        reason TEXT
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    # -- mutations ----------------------------------------------------------
    def record_429(self, ip: str, reason: str = "direct_429", generation: int = 0,
                   now: Optional[float] = None) -> QuarantineStage:
        """Record a Direct 429. First 429 -> QUARANTINED_12H.

        Already-quarantined IPs keep their stage and only refresh
        last_429_at / counts (so repeated 429s during the window do not
        reset the clock)."""
        now = now if now is not None else time.time()
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT quarantine_stage, first_429_at FROM direct_ip_quarantine WHERE ip=?",
                    (ip,),
                ).fetchone()
                if row is None:
                    stage = QuarantineStage.QUARANTINED_12H
                    conn.execute(
                        """INSERT INTO direct_ip_quarantine
                           (ip, first_429_at, last_429_at, quarantine_stage,
                            quarantine_until, probe_count, associated_generation, reason)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (ip, now, now, stage.value, now + QUARANTINE_12H_SECONDS,
                         0, generation, reason),
                    )
                else:
                    stage = QuarantineStage(row[0])
                    first_429_at = row[1]
                    if stage in (QuarantineStage.QUARANTINED_12H, QuarantineStage.PROBING_12H):
                        # Inside the 12h window: do NOT reset the clock. Keep the
                        # original first_429_at and its 12h boundary.
                        new_stage = QuarantineStage.QUARANTINED_12H
                        conn.execute(
                            """UPDATE direct_ip_quarantine
                               SET last_429_at=?, quarantine_stage=?,
                                   quarantine_until=?, associated_generation=?, reason=?
                               WHERE ip=?""",
                            (now, new_stage.value, first_429_at + QUARANTINE_12H_SECONDS,
                             generation, reason, ip),
                        )
                        stage = new_stage
                    elif stage in (QuarantineStage.HEALTHY, QuarantineStage.CANDIDATE):
                        # A fresh 429 after recovery -> new 12h window from now.
                        conn.execute(
                            """UPDATE direct_ip_quarantine
                               SET first_429_at=?, last_429_at=?, quarantine_stage=?,
                                   quarantine_until=?, associated_generation=?, reason=?
                               WHERE ip=?""",
                            (now, now, QuarantineStage.QUARANTINED_12H.value,
                             now + QUARANTINE_12H_SECONDS, generation, reason, ip),
                        )
                        stage = QuarantineStage.QUARANTINED_12H
                    else:
                        # Already 24h/unavailable: keep stage, just refresh time.
                        conn.execute(
                            "UPDATE direct_ip_quarantine SET last_429_at=? WHERE ip=?",
                            (now, ip),
                        )
                conn.commit()
                return stage
            finally:
                conn.close()

    def probe(self, ip: str, success: bool, now: Optional[float] = None) -> QuarantineStage:
        """Advance the quarantine state machine after a controlled probe.

        Rules (Section 7, 19):
          * QUARANTINED_12H + success -> CANDIDATE (then business success -> HEALTHY)
          * QUARANTINED_12H + failure -> QUARANTINED_24H (extend)
          * QUARANTINED_24H + success -> CANDIDATE
          * QUARANTINED_24H + failure -> UNAVAILABLE (never auto re-enable)
          * CANDIDATE + success -> HEALTHY
          * CANDIDATE + failure -> back to QUARANTINED_24H
        Time alone NEVER flips a quarantined stage to HEALTHY; only a probe
        success can.
        """
        now = now if now is not None else time.time()
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT quarantine_stage, first_429_at FROM direct_ip_quarantine WHERE ip=?",
                    (ip,),
                ).fetchone()
                if row is None:
                    return QuarantineStage.HEALTHY
                stage = QuarantineStage(row[0])
                first_429_at = row[1]
                if success:
                    if stage in (QuarantineStage.QUARANTINED_12H, QuarantineStage.QUARANTINED_24H,
                                 QuarantineStage.PROBING_12H, QuarantineStage.PROBING_24H):
                        new_stage = QuarantineStage.CANDIDATE
                    elif stage == QuarantineStage.CANDIDATE:
                        new_stage = QuarantineStage.HEALTHY
                    else:
                        new_stage = stage
                else:
                    if stage in (QuarantineStage.QUARANTINED_12H, QuarantineStage.PROBING_12H):
                        new_stage = QuarantineStage.QUARANTINED_24H
                    elif stage in (QuarantineStage.QUARANTINED_24H, QuarantineStage.PROBING_24H,
                                   QuarantineStage.CANDIDATE):
                        new_stage = QuarantineStage.UNAVAILABLE
                    else:
                        new_stage = stage

                # RULE B (GPT review): 24h window is ABSOLUTE time from the FIRST
                # 429 (first_429_at + 24h), never chained from the 12h probe.
                if new_stage == QuarantineStage.QUARANTINED_24H and first_429_at:
                    until = first_429_at + QUARANTINE_24H_SECONDS
                else:
                    until = None

                # CAS transition: only advance if the stage is still what we
                # read; two concurrent probes cannot both win.
                if until is not None:
                    cur = conn.execute(
                        """UPDATE direct_ip_quarantine
                           SET quarantine_stage=?, quarantine_until=?, last_probe_at=?,
                               probe_count=probe_count+1, last_probe_status=?
                           WHERE ip=? AND quarantine_stage=?""",
                        (new_stage.value, until, now, "ok" if success else "fail", ip, stage.value),
                    )
                else:
                    cur = conn.execute(
                        """UPDATE direct_ip_quarantine
                           SET quarantine_stage=?, last_probe_at=?,
                               probe_count=probe_count+1, last_probe_status=?
                           WHERE ip=? AND quarantine_stage=?""",
                        (new_stage.value, now, "ok" if success else "fail", ip, stage.value),
                    )
                conn.commit()
                if cur.rowcount == 0:
                    # Lost a CAS race to a concurrent probe; re-read authoritative state.
                    r2 = conn.execute(
                        "SELECT quarantine_stage FROM direct_ip_quarantine WHERE ip=?", (ip,)).fetchone()
                    return QuarantineStage(r2[0]) if r2 else QuarantineStage.HEALTHY
                return new_stage
            finally:
                conn.close()

    def confirm_business_success(self, ip: str) -> QuarantineStage:
        """A real, non-probe business request succeeded through this IP while it
        was CANDIDATE -> promote to HEALTHY (Section 6)."""
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT quarantine_stage FROM direct_ip_quarantine WHERE ip=?",
                    (ip,),
                ).fetchone()
                if row is None:
                    return QuarantineStage.HEALTHY
                if QuarantineStage(row[0]) == QuarantineStage.CANDIDATE:
                    conn.execute(
                        "UPDATE direct_ip_quarantine SET quarantine_stage=? WHERE ip=?",
                        (QuarantineStage.HEALTHY.value, ip),
                    )
                    conn.commit()
                    return QuarantineStage.HEALTHY
                return QuarantineStage(row[0])
            finally:
                conn.close()

    # -- queries ------------------------------------------------------------
    def is_usable(self, ip: Optional[str]) -> bool:
        """True only for HEALTHY or CANDIDATE (candidate still needs a business
        confirmation but is allowed a single trial)."""
        if not ip:
            return True
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT quarantine_stage FROM direct_ip_quarantine WHERE ip=?",
                    (ip,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return True
        return QuarantineStage(row[0]) not in _BLOCKED_STAGES

    def get_state(self, ip: str) -> Optional[dict]:
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    """SELECT ip, first_429_at, last_429_at, quarantine_stage,
                              quarantine_until, probe_count, last_probe_at,
                              last_probe_status, associated_generation, reason
                       FROM direct_ip_quarantine WHERE ip=?""",
                    (ip,),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        return {
            "ip": row[0],
            "first_429_at": row[1],
            "last_429_at": row[2],
            "quarantine_stage": row[3],
            "quarantine_until": row[4],
            "probe_count": row[5],
            "last_probe_at": row[6],
            "last_probe_status": row[7],
            "associated_generation": row[8],
            "reason": row[9],
        }

    def all_states(self) -> List[dict]:
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    """SELECT ip, first_429_at, last_429_at, quarantine_stage,
                              quarantine_until, probe_count, last_probe_at,
                              last_probe_status, associated_generation, reason
                       FROM direct_ip_quarantine ORDER BY first_429_at DESC"""
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "ip": r[0], "first_429_at": r[1], "last_429_at": r[2],
                "quarantine_stage": r[3], "quarantine_until": r[4],
                "probe_count": r[5], "last_probe_at": r[6],
                "last_probe_status": r[7], "associated_generation": r[8],
                "reason": r[9],
            }
            for r in rows
        ]

    def quarantined_count(self) -> int:
        return sum(1 for s in self.all_states() if QuarantineStage(s["quarantine_stage"]) in _BLOCKED_STAGES)


# ---------------------------------------------------------------------------
# Affinity signals audit (Section 4, 5, 14)
# ---------------------------------------------------------------------------
class SignalClass(str, Enum):
    STABLE = "STABLE"                       # observed, persists across requests
    RESETTABLE = "RESETTABLE"               # proxy/client controlled, rebuildable
    PROVIDER_CONTROLLED = "PROVIDER_CONTROLLED"  # server-issued / auth-bound
    UNKNOWN = "UNKNOWN"                     # cannot determine without upstream


# Upstream-visible session / client headers that OpenCode forwards.
UPSTREAM_VISIBLE_SESSION_HEADERS = {
    "x-opencode-session",
    "x-opencode-agent",
    "x-opencode-task",
    "x-opencode-subagent",
    "x-opencode-conversation-id",
    "x-opencode-version",
    "anthropic-version",
}

# Headers we must NEVER forge (provider/auth-bound -> NON_RESETTABLE).
NON_RESETTABLE_AFFINITY_SIGNALS = {
    "authorization",
    "x-api-key",
    "anthropic-version",
    "x-request-id",  # server-echoed; do not invent
}

# Signals the proxy/client can legitimately rebuild on a new affinity epoch.
RESETTABLE_AFFINITY_SIGNALS = {
    "user-agent",
    "x-opencode-version",
    "transport/session-pool",
    "tls-client-profile",
    "connection-reuse",
}


def audit_session_propagation(headers: Dict[str, str]) -> dict:
    """Audit how the OpenCode logical session id propagates (Section 4).

    Returns the logical_session_id and the set of upstream-visible
    session/client headers actually present on the request.
    """
    norm = {k.lower(): v for k, v in (headers or {}).items()}
    logical = norm.get("x-opencode-session") or norm.get("x-opencode-conversation-id")
    upstream_headers = {k: v for k, v in norm.items() if k in UPSTREAM_VISIBLE_SESSION_HEADERS}
    return {
        "logical_session_id": logical,
        "id_source": "x-opencode-session" if "x-opencode-session" in norm
                     else ("x-opencode-conversation-id" if "x-opencode-conversation-id" in norm else None),
        "upstream_visible_session_headers": upstream_headers,
        "provider_controlled_present": {k: v for k, v in norm.items() if k in NON_RESETTABLE_AFFINITY_SIGNALS},
    }


def classify_affinity_signals(headers: Dict[str, str]) -> Dict[str, str]:
    """Build an ObservedAffinitySignals map (Section 5).

    Provider-controlled headers -> PROVIDER_CONTROLLED (NOT resettable).
    Proxy/client-generated headers -> RESETTABLE.
    Everything else -> UNKNOWN (never forged).
    """
    norm = {k.lower(): v for k, v in (headers or {}).items()}
    out: Dict[str, str] = {}
    for k, v in norm.items():
        if k in NON_RESETTABLE_AFFINITY_SIGNALS:
            out[k] = SignalClass.PROVIDER_CONTROLLED.value
        elif k in RESETTABLE_AFFINITY_SIGNALS:
            out[k] = SignalClass.RESETTABLE.value
        elif k in UPSTREAM_VISIBLE_SESSION_HEADERS:
            # A session/agent id the client emits every request and the proxy
            # is allowed to keep stable (logical) but may open a new upstream
            # affinity epoch under. Treated as STABLE but RESETTABLE-in-epoch.
            out[k] = SignalClass.RESETTABLE.value
        else:
            out[k] = SignalClass.UNKNOWN.value
    return out


def observed_device_signal_hash(headers: Dict[str, str], egress_ip: Optional[str] = None) -> str:
    """Compute a comparison-only hash of the observed stable device/client
    signals (Section 14). Stores NO raw sensitive value -- only a hash used to
    tell "did the affinity domain change between before/after recovery"."""
    norm = {k.lower(): v for k, v in (headers or {}).items()}
    # Only include stable, non-secret signals.
    stable = {k: v for k, v in norm.items()
              if k in (UPSTREAM_VISIBLE_SESSION_HEADERS | RESETTABLE_AFFINITY_SIGNALS)}
    material = json.dumps(stable, sort_keys=True) + f"|egress:{egress_ip or ''}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Affinity registry (Section 3, 14)
# ---------------------------------------------------------------------------
class AffinityStateEnum(str, Enum):
    CLEAN = "CLEAN"
    TAINTED = "TAINTED"


class ContentStateEnum(str, Enum):
    CLEAN = "CLEAN"
    TAINTED = "TAINTED"


@dataclass
class AffinityState:
    logical_session_id: str
    id_source: Optional[str] = None
    upstream_affinity_epoch: int = 0
    egress_generation: int = 0
    content_generation: int = 0
    client_instance_generation: int = 0
    affinity_state: str = AffinityStateEnum.CLEAN.value
    content_state: str = ContentStateEnum.CLEAN.value
    observed_device_signal_hash: Optional[str] = None
    # Recovery-budget bookkeeping (Section 22): when the session's first
    # recovery started and how many affinity resets it has consumed.
    first_429_at: Optional[float] = None
    recovery_attempts: int = 0
    last_updated: float = field(default_factory=time.time)


class AffinityRegistry:
    """Per-logical-session affinity bookkeeping.

    The logical_session_id (OpenCode conversation) is immutable here; only the
    upstream-facing generations/epochs change across recovery (Section 3).
    """

    def __init__(self, db_path: Optional[str] = None):
        self._lock = threading.RLock()
        self._sessions: Dict[str, AffinityState] = {}
        # canonical history per session: the untouched source of truth used to
        # derive outbound generations (Section 11/12).
        self._canonical: Dict[str, dict] = {}
        # P1-5 (GPT review): optional SQLite recovery ledger so recovery budgets,
        # epochs and taint state survive container restarts. None = memory only.
        self.db_path = db_path
        if db_path:
            self._init_ledger()

    def _init_ledger(self) -> None:
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""CREATE TABLE IF NOT EXISTS affinity_sessions (
                logical_session_id TEXT PRIMARY KEY,
                id_source TEXT,
                affinity_epoch INTEGER DEFAULT 0,
                egress_generation INTEGER DEFAULT 0,
                content_generation INTEGER DEFAULT 0,
                client_instance_generation INTEGER DEFAULT 0,
                affinity_state TEXT,
                content_state TEXT,
                recovery_attempts INTEGER DEFAULT 0,
                first_429_at REAL,
                observed_device_signal_hash TEXT,
                updated_at REAL
            )""")
            conn.commit()
            # Load persisted sessions into memory.
            for r in conn.execute(
                    """SELECT logical_session_id, id_source, affinity_epoch, egress_generation,
                              content_generation, client_instance_generation, affinity_state,
                              content_state, recovery_attempts, first_429_at,
                              observed_device_signal_hash
                       FROM affinity_sessions""").fetchall():
                st = AffinityState(
                    logical_session_id=r[0], id_source=r[1],
                    upstream_affinity_epoch=r[2] or 0, egress_generation=r[3] or 0,
                    content_generation=r[4] or 0, client_instance_generation=r[5] or 0,
                    affinity_state=r[6] or AffinityStateEnum.CLEAN.value,
                    content_state=r[7] or ContentStateEnum.CLEAN.value,
                    recovery_attempts=r[8] or 0, first_429_at=r[9],
                    observed_device_signal_hash=r[10],
                )
                self._sessions[r[0]] = st
        finally:
            conn.close()

    def _persist(self, logical_session_id: str) -> None:
        if not self.db_path:
            return
        st = self._sessions.get(logical_session_id)
        if st is None:
            return
        try:
            conn = sqlite3.connect(self.db_path, timeout=5)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """INSERT OR REPLACE INTO affinity_sessions
                       (logical_session_id, id_source, affinity_epoch, egress_generation,
                        content_generation, client_instance_generation, affinity_state,
                        content_state, recovery_attempts, first_429_at,
                        observed_device_signal_hash, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (st.logical_session_id, st.id_source, st.upstream_affinity_epoch,
                     st.egress_generation, st.content_generation,
                     st.client_instance_generation, st.affinity_state, st.content_state,
                     st.recovery_attempts, st.first_429_at, st.observed_device_signal_hash,
                     time.time()),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            log.debug("affinity session ledger persist failed: %s", exc)

    def get_or_create(self, logical_session_id: str, id_source: Optional[str] = None,
                      egress_generation: int = 0) -> AffinityState:
        with self._lock:
            st = self._sessions.get(logical_session_id)
            if st is None:
                st = AffinityState(
                    logical_session_id=logical_session_id,
                    id_source=id_source,
                    egress_generation=egress_generation,
                )
                self._sessions[logical_session_id] = st
                self._persist(logical_session_id)
            return st

    def get(self, logical_session_id: str) -> Optional[AffinityState]:
        with self._lock:
            return self._sessions.get(logical_session_id)

    def mark_tainted(self, logical_session_id: str) -> Optional[AffinityState]:
        with self._lock:
            st = self._sessions.get(logical_session_id)
            if st is None:
                return None
            st.affinity_state = AffinityStateEnum.TAINTED.value
            st.content_state = ContentStateEnum.TAINTED.value
            st.last_updated = time.time()
            self._persist(logical_session_id)
            return st

    def mark_tainted_by_generation(self, generation: int) -> int:
        """Section 15: mark ALL active sessions that were using the given
        egress generation as AFFINITY_TAINTED (they share the tainted
        affinity domain). Returns the number of sessions marked."""
        with self._lock:
            count = 0
            for st in self._sessions.values():
                if st.egress_generation == generation and st.affinity_state != AffinityStateEnum.TAINTED.value:
                    st.affinity_state = AffinityStateEnum.TAINTED.value
                    st.content_state = ContentStateEnum.TAINTED.value
                    st.last_updated = time.time()
                    count += 1
                    self._persist(st.logical_session_id)
            return count

    def touch_first_429(self, logical_session_id: str, ts: float) -> None:
        """Record when this session's recovery budget window started (first
        Direct 429). Only the first call sets it; later calls do not reset."""
        with self._lock:
            st = self._sessions.get(logical_session_id)
            if st is not None and st.first_429_at is None:
                st.first_429_at = ts
                self._persist(logical_session_id)

    def record_recovery(self, logical_session_id: str, *, egress_generation: int,
                        affinity_epoch: int, content_generation: int,
                        client_instance_generation: int,
                        device_signal_hash: Optional[str]) -> Optional[AffinityState]:
        with self._lock:
            st = self._sessions.get(logical_session_id)
            if st is None:
                return None
            st.upstream_affinity_epoch = affinity_epoch
            st.egress_generation = egress_generation
            st.content_generation = content_generation
            st.client_instance_generation = client_instance_generation
            st.affinity_state = AffinityStateEnum.CLEAN.value
            st.content_state = ContentStateEnum.CLEAN.value
            st.observed_device_signal_hash = device_signal_hash
            st.recovery_attempts += 1  # Section 22: bounded affinity resets
            st.last_updated = time.time()
            self._persist(logical_session_id)
            return st

    def set_canonical(self, logical_session_id: str, payload: dict) -> None:
        """Snapshot the canonical (untouched) request payload."""
        with self._lock:
            self._canonical[logical_session_id] = json.loads(json.dumps(payload))

    def get_canonical(self, logical_session_id: str) -> Optional[dict]:
        with self._lock:
            c = self._canonical.get(logical_session_id)
            return json.loads(json.dumps(c)) if c is not None else None

    def snapshot(self, logical_session_id: str) -> Optional[dict]:
        st = self.get(logical_session_id)
        if st is None:
            return None
        return {
            "logical_session_id": st.logical_session_id,
            "id_source": st.id_source,
            "egress_generation": st.egress_generation,
            "affinity_epoch": st.upstream_affinity_epoch,
            "content_generation": st.content_generation,
            "client_instance_generation": st.client_instance_generation,
            "affinity_state": st.affinity_state,
            "content_state": st.content_state,
            "observed_device_signal_hash": st.observed_device_signal_hash,
        }


# ---------------------------------------------------------------------------
# Content rewrite for affinity recovery (Section 11, 12)
# ---------------------------------------------------------------------------
_SYNTHETIC_ARTIFACT_MARKERS = (
    "429",
    "rate limit",
    "rate-limit",
    "ratelimit",
    "retry-after",
    "too many requests",
    "rate limiter",
    "rate_limit_error",
    "ratelimiterror",
    "transport failure",
    "connection reset",
    "upstream unavailable",
    "try again later",
    "slow down",
)


def _is_synthetic_artifact(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    # Ratio-based: a normal user question like "what does HTTP 429 mean?" must
    # NEVER be dropped. Only flag when the message is (almost) entirely error
    # boilerplate. (GPT review: provenance-based removal, not substring match.)
    if any(marker in low for marker in _SYNTHETIC_ARTIFACT_MARKERS):
        marker_hits = sum(1 for marker in _SYNTHETIC_ARTIFACT_MARKERS if marker in low)
        if len(low) <= 200 or marker_hits >= 2 or low.strip().startswith(("http", "error", "rate", "too many", "upstream")):
            return True
    return False


def remove_synthetic_artifacts(messages: List[dict]) -> Tuple[List[dict], bool]:
    """Strip proxy/upstream failure artifacts injected into the conversation
    (Section 11). Only ASSISTANT/TOOL messages are candidates for removal --
    USER/SYSTEM messages are NEVER dropped, so a user asking "what is HTTP 429?"
    is preserved verbatim (GPT review: provenance-based, not substring-based)."""
    changed = False
    cleaned: List[dict] = []
    for m in messages:
        role = m.get("role", "")
        content = m.get("content")
        if role not in ("assistant", "tool"):
            cleaned.append(m)  # user/system: never synthetic
            continue
        if isinstance(content, str):
            if _is_synthetic_artifact(content):
                changed = True
                continue
            cleaned.append(m)
        elif isinstance(content, list):
            kept_parts = []
            for part in content:
                if isinstance(part, dict):
                    t = part.get("text") or part.get("content") or ""
                    if _is_synthetic_artifact(t):
                        changed = True
                        continue
                    kept_parts.append(part)
                elif isinstance(part, str):
                    if _is_synthetic_artifact(part):
                        changed = True
                        continue
                    kept_parts.append(part)
            if not kept_parts:
                # Whole message was synthetic; drop it.
                changed = True
                continue
            new_m = dict(m)
            new_m["content"] = kept_parts
            cleaned.append(new_m)
        else:
            cleaned.append(m)
    return cleaned, changed


def rewrite_conversation_for_affinity_recovery(payload: dict, strategy: str = "compress_context",
                                               max_tool_output_chars: int = 2000) -> Tuple[dict, int]:
    """Produce an outbound generation that preserves semantics but changes the
    upstream *representation* (Section 11/12). The canonical history is NOT
    mutated; this returns a derived outbound payload + new content_generation.

    Strategies:
      * drop_history      -> keep only the last user message (lossy, used only
                             when nothing else is viable).
      * compress_context  -> keep system prompt + last user message, summarize
                             the rest into a system note, compress repeated /
                             oversized tool outputs, drop synthetic artifacts.
    """
    new_payload = json.loads(json.dumps(payload))
    messages = new_payload.get("messages")
    content_generation = 1
    if not isinstance(messages, list) or not messages:
        return new_payload, content_generation

    cleaned, _ = remove_synthetic_artifacts(messages)
    if strategy == "drop_history":
        last_user = [m for m in cleaned if m.get("role") == "user"]
        if last_user:
            new_payload["messages"] = [last_user[-1]]
        return new_payload, content_generation

    # compress_context (default, semantics-preserving)
    system_msgs = [m for m in cleaned if m.get("role") == "system"]
    others = [m for m in cleaned if m.get("role") != "system"]
    last_user = [m for m in others if m.get("role") == "user"]
    history = [m for m in others if m.get("role") != "user"]

    # Compress oversized tool outputs inside history.
    for m in history:
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    t = part.get("content")
                    if isinstance(t, str) and len(t) > max_tool_output_chars:
                        part["content"] = t[:max_tool_output_chars] + "...[compressed]"
        elif isinstance(content, str) and len(content) > max_tool_output_chars:
            m["content"] = content[:max_tool_output_chars] + "...[compressed]"

    summary_parts = []
    if history:
        summary_parts.append("Prior conversation (summarized for continuity):")
        for m in history[-6:]:
            role = m.get("role", "?")
            text = _content_to_text(m.get("content", ""))
            summary_parts.append(f"- {role}: {text[:240]}")
    summary_text = "\n".join(summary_parts)

    new_messages: List[dict] = []
    if system_msgs:
        base_system = system_msgs[-1]
        new_messages.append(base_system)
    if summary_text:
        new_messages.append({"role": "system", "content": summary_text})
    if last_user:
        new_messages.append(last_user[-1])
    new_payload["messages"] = new_messages
    return new_payload, content_generation


def _content_to_text(content) -> str:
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


# ---------------------------------------------------------------------------
# Recovery result + engine (Section 6, 13, 16, 22)
# ---------------------------------------------------------------------------
@dataclass
class RecoveryResult:
    success: bool
    reason: str
    logical_session_id: str
    old_ip: Optional[str] = None
    new_ip: Optional[str] = None
    old_egress_generation: int = 0
    new_egress_generation: int = 0
    old_affinity_epoch: int = 0
    new_affinity_epoch: int = 0
    old_content_generation: int = 0
    new_content_generation: int = 0
    old_client_instance_generation: int = 0
    new_client_instance_generation: int = 0
    logical_session_stable: bool = True
    attempts: int = 0


# ---------------------------------------------------------------------------
# Request-scoped immutable egress snapshot (GPT review P0-2)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EgressSnapshot:
    """Frozen at the moment an outbound request is SENT. Response handling
    (429 quarantine, business-success promotion) MUST use this snapshot -- never
    the egress cache read at response time (TOCTOU: a late response from gen-N
    must not be attributed to gen-N+1's IP)."""
    ip: Optional[str] = None
    egress_generation: int = 0
    affinity_epoch: int = 0
    client_instance_generation: int = 0
    content_generation: int = 0
    route: str = "direct"  # "direct" | "residential"


class DirectAffinityRecovery:
    """Coordinates a full Affinity Epoch Reset under singleflight (Section 16).

    The recovery is atomic: ONE owner runs
        detect -> quarantine old IP -> mark tainted -> rotate direct egress
        -> reset client/session -> new affinity epoch -> rewrite content
        -> commit new generation -> publish result
    Every other concurrent caller for the same egress generation waits for and
    reuses the single result.

    Global egress fencing (GPT review P0-1): the singleflight key is the
    OBSERVED egress_generation (from the caller's EgressSnapshot), NOT the
    session id. WARP rotation is a global side effect -- if generation G was
    already rotated by another session, a later caller on G is REBASED (its
    session state is aligned to the new generation) instead of rotating again.
    """

    def __init__(self, quarantine: DirectIPQuarantine, registry: AffinityRegistry,
                 rotate_fn: Callable[[], Optional[str]],
                 get_egress_ip_fn: Callable[[], Optional[str]],
                 current_egress_generation_fn: Callable[[], int],
                 bump_egress_generation_fn: Callable[[], int],
                 new_client_session_fn: Callable[[], int],
                 probe_fn: Optional[Callable[[str], bool]] = None):
        self.quarantine = quarantine
        self.registry = registry
        self.rotate_fn = rotate_fn
        self.get_egress_ip_fn = get_egress_ip_fn
        self.current_egress_generation_fn = current_egress_generation_fn
        self.bump_egress_generation_fn = bump_egress_generation_fn
        self.new_client_session_fn = new_client_session_fn
        self.probe_fn = probe_fn
        self._lock = threading.Lock()
        # (generation, in_progress, result)
        self._transition: Optional[Tuple[int, bool, Optional[RecoveryResult]]] = None
        self._done = threading.Event()
        # GPT review: rotate_fn may optionally accept a remaining-deadline arg.
        # Detect via signature so no-arg lambdas (tests) keep working.
        try:
            self._rotate_accepts_time = len(inspect.signature(rotate_fn).parameters) > 0
        except (TypeError, ValueError):
            self._rotate_accepts_time = False

    def _call_rotate(self, remaining: float) -> Optional[str]:
        if self._rotate_accepts_time:
            return self.rotate_fn(remaining)
        return self.rotate_fn()

    # -- manual /rotate endpoint (all egress mutation goes through this lock) --
    def ensure_ready(self, logical_session_id: str,
                     snapshot: EgressSnapshot,
                     id_source: Optional[str] = None) -> bool:
        """P0-3 (data plane consumption): called BEFORE every direct outbound.
        Returns True if the session is safe to send now.

        If the session was marked AFFINITY_TAINTED (or is bound to an egress
        generation older than the current one), align it to the current
        generation WITHOUT rotating (rotation is a global transition owned by
        the coordinator). The handler must then rebuild the outbound content
        (rewrite) before sending."""
        current_gen = self.current_egress_generation_fn()
        st = self.registry.get(logical_session_id)
        if st is None:
            # Never seen this session; create a baseline bound to current gen.
            self.registry.get_or_create(logical_session_id, id_source, current_gen)
            return True
        tainted = st.affinity_state == AffinityStateEnum.TAINTED.value
        stale = st.egress_generation < current_gen
        if not tainted and not stale:
            return True  # clean and current -> safe to send

        # Rebase WITHOUT rotation (global transition is owned elsewhere).
        old_epoch = st.upstream_affinity_epoch
        old_content = st.content_generation
        old_client = st.client_instance_generation
        self.registry.record_recovery(
            logical_session_id,
            egress_generation=current_gen,
            affinity_epoch=old_epoch + 1,
            content_generation=old_content + 1,
            client_instance_generation=old_client + 1,
            device_signal_hash=observed_device_signal_hash({}, snapshot.ip),
        )
        return False  # content must be rewritten before sending

    def manual_rotate(self) -> RecoveryResult:
        """Single entry point for manual /rotate: rotate direct egress under
        the same global lock + IP validation as recovery. Returns a lightweight
        RecoveryResult so the endpoint can report old/new IP."""
        now = time.time()
        gen = self.current_egress_generation_fn()
        old_ip = self.get_egress_ip_fn()
        with self._lock:
            t = self._transition
            if t is not None and t[0] == gen and t[1]:
                # A recovery is in flight for this generation; do not fight it.
                return RecoveryResult(False, "rotation-in-flight", "manual",
                                      old_ip=old_ip, old_egress_generation=gen)
            self._transition = (gen, True, None)
            self._done.clear()
        try:
            candidate = self._call_rotate(TOTAL_RECOVERY_DEADLINE_MS / 1000.0)
            if not candidate or candidate == old_ip or not self.quarantine.is_usable(candidate):
                res = RecoveryResult(False, "rotation-rejected", "manual",
                                     old_ip=old_ip, old_egress_generation=gen, attempts=1)
            else:
                new_gen = self.bump_egress_generation_fn()
                res = RecoveryResult(True, "manual-rotate", "manual",
                                     old_ip=old_ip, new_ip=candidate,
                                     old_egress_generation=gen, new_egress_generation=new_gen,
                                     attempts=1)
        finally:
            with self._lock:
                self._transition = (gen, False, res)
            self._done.set()
        return res

    def coordinate(self, logical_session_id: str,
                   snapshot: Optional[EgressSnapshot] = None,
                   id_source: Optional[str] = None,
                   headers: Optional[dict] = None,
                   now: Optional[float] = None) -> RecoveryResult:
        now = now if now is not None else time.time()
        # Backward-compat: legacy signature coordinate(sid, id_source=, headers=)
        # builds a snapshot from the CURRENT egress identity.
        if snapshot is None or not isinstance(snapshot, EgressSnapshot):
            snapshot = EgressSnapshot(
                ip=self.get_egress_ip_fn(),
                egress_generation=self.current_egress_generation_fn(),
            )
            if id_source and not isinstance(id_source, str):
                headers = id_source
                id_source = None
        observed_gen = snapshot.egress_generation
        current_gen = self.current_egress_generation_fn()

        # P0-1/P0-2 fencing: if the world has already moved past the generation
        # this request was sent on, another session already performed the global
        # transition. DO NOT rotate again -- quarantine our observed IP and
        # rebase this session onto the current generation.
        if observed_gen < current_gen:
            return self._rebase_onto_current(logical_session_id, snapshot, id_source, current_gen, now)

        gen = observed_gen

        # Singleflight: if a transition for this generation is already in
        # progress, wait for the owner's completion event and reuse its result.
        # A completed SUCCESS result for the same generation is cached until a
        # NEW generation starts. A FAILURE result (e.g. one session's recovery
        # budget exhausted) is only reused by the SAME session -- other
        # sessions may start their own transition.
        with self._lock:
            t = self._transition
            if t is not None and t[0] == gen and not t[1] and t[2] is not None:
                if t[2].success or t[2].logical_session_id == logical_session_id:
                    return t[2]  # completed for this generation
            if t is not None and t[0] == gen and t[1]:
                owner = False  # in progress by another owner
            else:
                owner = True
            if owner:
                self._transition = (gen, True, None)
                self._done.clear()

        if not owner:
            # Wait for the owner; the owner's rotate can take up to 35s, so the
            # wait window spans the full recovery deadline, not a fixed 10s.
            self._done.wait(timeout=TOTAL_RECOVERY_DEADLINE_MS / 1000.0 + 30)
            with self._lock:
                t = self._transition
                if t is not None and t[0] == gen and t[2] is not None:
                    return t[2]
            return RecoveryResult(False, "transition-timeout", logical_session_id,
                                  old_egress_generation=gen, new_egress_generation=gen)

        try:
            result = self._run_owner(logical_session_id, snapshot, id_source, headers, gen, now)
        finally:
            self._done.set()
        return result

    def _rebase_onto_current(self, logical_session_id: str, snapshot: EgressSnapshot,
                             id_source: Optional[str],
                             current_gen: int, now: float) -> RecoveryResult:
        """P0-1: another session already transitioned the egress past our
        observed generation. Quarantine our observed IP, mark tainted, then
        align THIS session to the current generation without rotating again."""
        if snapshot.ip:
            self.quarantine.record_429(snapshot.ip, generation=snapshot.egress_generation, now=now)
        st = self.registry.get_or_create(logical_session_id, id_source, current_gen)
        # Align session generations onto the current egress without consuming
        # rotation budget (the rotation itself already happened globally).
        old_epoch = st.upstream_affinity_epoch
        old_content = st.content_generation
        old_client = st.client_instance_generation
        self.registry.record_recovery(
            logical_session_id,
            egress_generation=current_gen,
            affinity_epoch=old_epoch + 1,
            content_generation=old_content + 1,
            client_instance_generation=old_client + 1,
            device_signal_hash=observed_device_signal_hash(snapshot and {}, snapshot.ip),
        )
        return RecoveryResult(
            success=True, reason="rebase-onto-current", logical_session_id=logical_session_id,
            old_ip=snapshot.ip, old_egress_generation=snapshot.egress_generation,
            new_egress_generation=current_gen,
            old_affinity_epoch=old_epoch, new_affinity_epoch=old_epoch + 1,
            old_content_generation=old_content, new_content_generation=old_content + 1,
            old_client_instance_generation=old_client, new_client_instance_generation=old_client + 1,
            logical_session_stable=True, attempts=0,
        )

    def _run_owner(self, logical_session_id: str, snapshot: EgressSnapshot,
                   id_source: Optional[str],
                   headers: Optional[dict], gen: int, now: float) -> RecoveryResult:
        # GPT review: recovery deadline uses monotonic clock (wall clock is only
        # for 12h/24h quarantine windows); remaining budget is passed into each
        # blocking step (rotate), not just checked at the loop top.
        deadline = time.monotonic() + TOTAL_RECOVERY_DEADLINE_MS / 1000.0
        old_ip = snapshot.ip if snapshot.ip else self.get_egress_ip_fn()

        st = self.registry.get_or_create(logical_session_id, id_source, gen)
        old_epoch = st.upstream_affinity_epoch
        old_content = st.content_generation
        old_client = st.client_instance_generation
        self.registry.touch_first_429(logical_session_id, now)

        def _fail(reason: str, attempts: int = 0) -> RecoveryResult:
            res = RecoveryResult(False, reason, logical_session_id,
                                 old_ip=old_ip, old_egress_generation=gen,
                                 old_affinity_epoch=old_epoch,
                                 old_content_generation=old_content,
                                 old_client_instance_generation=old_client,
                                 attempts=attempts)
            with self._lock:
                self._transition = (gen, False, res)
            return res

        # Section 22: enforce recovery budgets BEFORE starting another
        # transition -- no IP->epoch->content infinite loops.
        if st.content_generation >= MAX_CONTENT_GENERATIONS:
            return _fail("max-content-generations")
        if st.recovery_attempts >= AFFINITY_RESET_MAX_ATTEMPTS:
            return _fail("max-affinity-resets")
        if st.first_429_at is not None and (now - st.first_429_at) > TOTAL_RECOVERY_DEADLINE_MS / 1000.0:
            return _fail("recovery-deadline")

        # 1) Quarantine the offending Direct IP (12h).
        if old_ip:
            self.quarantine.record_429(old_ip, generation=gen, now=now)

        # 2) Mark active conversation(s) affinity-tainted (Section 15: all
        #    sessions sharing this egress generation).
        self.registry.mark_tainted_by_generation(gen)

        # 3) Rotate direct egress until we get a DIFFERENT, NON-quarantined,
        #    business-healthy IP, bounded by attempts + total deadline
        #    (Section 9, 20, 22).
        new_ip = None
        attempts = 0
        while attempts < DIRECT_ROTATION_MAX_ATTEMPTS:
            attempts += 1
            if time.monotonic() > deadline:
                return _fail("recovery-deadline", attempts)
            remaining = max(0.0, deadline - time.monotonic())
            candidate = self._call_rotate(remaining) if remaining > 0 else None
            if not candidate or candidate == old_ip or not self.quarantine.is_usable(candidate):
                time.sleep(DIRECT_ROTATION_BACKOFF_MS / 1000.0)
                continue
            # Section 20: business-path probe before committing the candidate.
            if self.probe_fn is not None and not self.probe_fn(candidate):
                log.warning("Direct candidate %s failed business probe; quarantining and rotating again", candidate)
                self.quarantine.record_429(candidate, generation=gen, now=now, reason="probe_failed")
                time.sleep(DIRECT_ROTATION_BACKOFF_MS / 1000.0)
                continue
            new_ip = candidate
            break

        if new_ip is None:
            return _fail("rotation-exhausted", attempts)

        # 4) Commit new generations: egress + affinity epoch + client transport
        #    + content generation (Section 6, 13).
        new_gen = self.bump_egress_generation_fn()
        new_epoch = old_epoch + 1
        new_client = self.new_client_session_fn()
        new_content = old_content + 1

        device_hash = observed_device_signal_hash(headers or {}, new_ip)
        self.registry.record_recovery(
            logical_session_id,
            egress_generation=new_gen,
            affinity_epoch=new_epoch,
            content_generation=new_content,
            client_instance_generation=new_client,
            device_signal_hash=device_hash,
        )

        res = RecoveryResult(
            success=True, reason="affinity-reset", logical_session_id=logical_session_id,
            old_ip=old_ip, new_ip=new_ip,
            old_egress_generation=gen, new_egress_generation=new_gen,
            old_affinity_epoch=old_epoch, new_affinity_epoch=new_epoch,
            old_content_generation=old_content, new_content_generation=new_content,
            old_client_instance_generation=old_client,
            new_client_instance_generation=new_client,
            logical_session_stable=True, attempts=attempts,
        )
        with self._lock:
            self._transition = (gen, False, res)
        return res


# ---------------------------------------------------------------------------
# Residential recovery limits (Section 18, 23)
# ---------------------------------------------------------------------------
RESIDENTIAL_MAX_ATTEMPTS = _env_int("RESIDENTIAL_MAX_ATTEMPTS", 4)
RESIDENTIAL_DEADLINE_MS = _env_int("RESIDENTIAL_DEADLINE_MS", 60_000)
RESIDENTIAL_BACKOFF_MS = _env_int("RESIDENTIAL_BACKOFF_MS", 1_500)

# Residential singleflight state (Section 18 inflight limit): only ONE paid
# residential recovery attempt runs at a time; concurrent callers join it.
_res_lock = threading.Lock()
_res_inflight = False
_res_seq = 0
_res_last_seq = -1
_res_last_result: Optional["ResidentialRecoveryResult"] = None
_res_done = threading.Event()


@dataclass
class ResidentialRecoveryResult:
    success: bool
    reason: str
    attempts: int = 0
    new_ip: Optional[str] = None


def coordinate_residential_recovery(rotate_fn: Callable[[], Optional[str]],
                                    now: Optional[float] = None) -> ResidentialRecoveryResult:
    """Residential (NEW_SESSION) recovery: rotate residential only.

    NEVER falls back to Direct (Section 17 RULE A). Bounded by attempts and a
    deadline. Returns failure if the paid pool cannot yield a usable exit.
    Singleflighted (Section 18 inflight limit): concurrent callers join the
    in-flight attempt instead of hammering the paid pool in parallel."""
    global _res_inflight, _res_seq, _res_last_seq, _res_last_result
    now = now if now is not None else time.time()

    with _res_lock:
        if _res_inflight:
            # Join the in-flight attempt; the rotate_fn will be executed by
            # the owner. Tag the flight so we do not read a stale result.
            seq = _res_seq
            wait = True
        else:
            _res_inflight = True
            _res_seq += 1
            seq = _res_seq
            wait = False
            _res_done.clear()  # fresh flight: clear the completion event

    if wait:
        _res_done.wait(timeout=RESIDENTIAL_DEADLINE_MS / 1000.0 + 10)
        with _res_lock:
            if _res_last_seq == seq and _res_last_result is not None:
                return _res_last_result
        return ResidentialRecoveryResult(False, "residential-inflight-timeout")

    try:
        deadline = now + RESIDENTIAL_DEADLINE_MS / 1000.0
        attempts = 0
        last_ip = None
        while attempts < RESIDENTIAL_MAX_ATTEMPTS:
            attempts += 1
            if time.time() > deadline:
                res = ResidentialRecoveryResult(False, "residential-deadline", attempts, last_ip)
                break
            ip = rotate_fn()
            if ip:
                last_ip = ip
                res = ResidentialRecoveryResult(True, "residential-ok", attempts, ip)
                break
            time.sleep(RESIDENTIAL_BACKOFF_MS / 1000.0)
        else:
            res = ResidentialRecoveryResult(False, "residential-exhausted", attempts, last_ip)
    finally:
        with _res_lock:
            _res_inflight = False
            _res_last_seq = seq
            _res_last_result = res
        _res_done.set()
    return res


# ---------------------------------------------------------------------------
# Residential budget meter (Section 23)
# ---------------------------------------------------------------------------
class ResidentialMeter:
    """Hard-budget accounting for paid residential traffic.

    Counts requests, probes, byte estimates and estimated cost; refuses to
    allow further residential spend once a hard budget is exceeded.
    """

    def __init__(self, hard_budget_requests: int = _env_int("RESIDENTIAL_HARD_BUDGET_REQUESTS", 5000),
                 hard_budget_usd: float = _env_float("RESIDENTIAL_HARD_BUDGET_USD", 10.0),
                 hard_budget_bytes: int = _env_int("RESIDENTIAL_HARD_BUDGET_BYTES", 0),
                 requests_per_usd: float = _env_float("RESIDENTIAL_REQUESTS_PER_USD", 1000.0)):
        self.hard_budget_requests = hard_budget_requests
        self.hard_budget_usd = hard_budget_usd
        self.hard_budget_bytes = hard_budget_bytes
        self.requests_per_usd = requests_per_usd
        self._lock = threading.Lock()
        self._counters = {
            "requests": 0,
            "probe_requests": 0,
            "bytes_up": 0,
            "bytes_down": 0,
            "failed_bytes": 0,
            "recovery_bytes": 0,
            "estimated_cost_usd": 0.0,
            "failed_requests": 0,
            "recovery_attempts": 0,
        }

    def record_request(self, bytes_up: int = 0, bytes_down: int = 0,
                       failed: bool = False, recovery: bool = False) -> None:
        with self._lock:
            c = self._counters
            c["requests"] += 1
            c["bytes_up"] += bytes_up
            c["bytes_down"] += bytes_down
            if failed:
                c["failed_requests"] += 1
                c["failed_bytes"] += bytes_up + bytes_down
            if recovery:
                c["recovery_attempts"] += 1
                c["recovery_bytes"] += bytes_up + bytes_down
            c["estimated_cost_usd"] += c["bytes_up"] / 1_000_000.0 / self.requests_per_usd if self.requests_per_usd else 0.0

    def record_probe(self, failed: bool = False) -> None:
        with self._lock:
            c = self._counters
            c["probe_requests"] += 1
            if failed:
                c["failed_requests"] += 1
                c["failed_bytes"] += 4096

    def try_reserve(self, projected_cost: float = 0.0) -> Optional[dict]:
        """GPT review (TOCTOU): check + reserve atomically inside the lock.
        Returns a reservation token when the request is admitted, None when the
        hard budget is already exceeded. Caller must call settle() when done."""
        with self._lock:
            reason = self._over_budget_locked()
            if reason:
                return None
            token = {
                "reserved": True,
                "projected_cost": projected_cost,
                "start": time.time(),
            }
            # Reserve capacity by counting the projected request now.
            self._counters["requests"] += 1
            return token

    def settle(self, token: Optional[dict], bytes_up: int = 0, bytes_down: int = 0,
               failed: bool = False, recovery: bool = False) -> None:
        """Finalize a reservation: adjust the provisional count with actual
        usage. If the token is None the call was already refused (no-op)."""
        if token is None:
            return
        with self._lock:
            c = self._counters
            # The reservation pre-counted one request; adjust with real bytes.
            if failed:
                c["failed_requests"] += 1
                c["failed_bytes"] += bytes_up + bytes_down
            c["bytes_up"] += bytes_up
            c["bytes_down"] += bytes_down
            if recovery:
                c["recovery_attempts"] += 1
                c["recovery_bytes"] += bytes_up + bytes_down
            if self.requests_per_usd:
                c["estimated_cost_usd"] += bytes_up / 1_000_000.0 / self.requests_per_usd

    def _over_budget_locked(self) -> Optional[str]:
        c = self._counters
        if self.hard_budget_requests and c["requests"] + c["probe_requests"] >= self.hard_budget_requests:
            return "residential-budget-requests"
        if self.hard_budget_usd and c["estimated_cost_usd"] >= self.hard_budget_usd:
            return "residential-budget-usd"
        if self.hard_budget_bytes and (c["bytes_up"] + c["bytes_down"]) >= self.hard_budget_bytes:
            return "residential-budget-bytes"
        return None

    def over_budget(self) -> Optional[str]:
        """Return a reason string when a hard budget is exceeded, else None."""
        with self._lock:
            return self._over_budget_locked()

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._counters)
