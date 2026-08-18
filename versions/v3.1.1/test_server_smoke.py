"""Server-level smoke + integration tests for the affinity recovery wiring.

These do NOT require a live upstream (opencode.ai / WARP). They:
  * import server with a temp DB,
  * exercise the new /api/affinity/* endpoints and the /metrics affinity block,
  * drive decide_429_recovery to verify RULE A / RULE B branching,
  * run a full direct affinity recovery through the wired engine using an
    injected rotate function (no real WARP).
"""

import os
import tempfile

# Point the data dir at a temp location BEFORE importing server (affinity.db is
# derived from METRICS_DB_PATH / AFFINITY_DB_PATH at import time).
_TMP = tempfile.mkdtemp()
os.environ["METRICS_DB_PATH"] = os.path.join(_TMP, "metrics.db")
os.environ["AFFINITY_DB_PATH"] = os.path.join(_TMP, "affinity.db")
os.environ["EGRESS_CACHE_TTL_SECONDS"] = "1"
os.environ["PROBE_INTERVAL"] = "3600"
os.environ["OPENCODE_ZEN_TARGET_BASE"] = "http://test.local/zen/v1"

import pytest
from fastapi.testclient import TestClient

import server as S
import affinity_state as A


@pytest.fixture
def client(monkeypatch):
    # Keep the real get_cached_egress (returns the full _egress_cache dict with
    # a "location" key); only stub the network egress lookups + rotator.
    monkeypatch.setattr(S, "get_public_ip", lambda: "1.1.1.1")
    monkeypatch.setattr(S, "get_ip_location", lambda ip: {"country": "Unknown", "flag": "🌐"})
    monkeypatch.setattr(S, "rotate_egress", lambda reason: (True, "2.2.2.2"))
    with TestClient(S.app) as c:
        yield c


def test_metrics_exposes_affinity_block(client):
    r = client.get("/metrics")
    assert r.status_code == 200
    data = r.json()
    assert "affinity" in data
    assert "quarantined_ip_count" in data["affinity"]
    assert "active_sessions" in data["affinity"]
    assert data["affinity"]["recovery_engine_ready"] is True


def test_quarantine_and_probe_endpoints(client, monkeypatch):
    r = client.get("/api/affinity/quarantine")
    assert r.status_code == 200
    assert r.json()["quarantined_ip_count"] == 0

    # Forced probe result (operator override; no network).
    r = client.post("/api/affinity/probe", json={"ip": "9.9.9.9", "force_result": True})
    assert r.status_code == 200
    assert r.json()["quarantine_stage"] == "HEALTHY"
    assert r.json()["forced"] is True

    # Real probe path: stub run_direct_ip_probe deterministically and verify
    # the endpoint wires the observed business result into the state machine.
    monkeypatch.setattr(S, "run_direct_ip_probe", lambda ip, timeout=8.0: (True, False, 429))
    r = client.post("/api/affinity/probe", json={"ip": "9.9.9.9"})
    assert r.status_code == 200
    assert r.json()["forced"] is False
    assert r.json()["transport_ok"] is True
    assert r.json()["business_ok"] is False
    assert r.json()["http_status"] == 429


def test_run_direct_ip_probe_deterministic_failure():
    """run_direct_ip_probe must fail fast (transport_ok=False) against an
    unreachable endpoint -- no hanging, no false business-healthy."""
    transport_ok, business_ok, http_status = S.run_direct_ip_probe(timeout=2.0) \
        if False else _probe_unreachable()
    assert transport_ok is False
    assert business_ok is False
    assert http_status is None


def _probe_unreachable():
    # Point the probe at a closed port on localhost for a deterministic fail.
    from unittest import mock
    with mock.patch.object(S, "TARGET_ZEN_BASE", "http://127.0.0.1:9/zen/v1"):
        return S.run_direct_ip_probe(timeout=2.0)


def test_audit_endpoint_classifies_signals(client):
    r = client.post("/api/affinity/audit", json={
        "headers": {"x-opencode-session": "abc", "authorization": "Bearer x", "user-agent": "y"},
        "egress_ip": "1.2.3.4",
    })
    assert r.status_code == 200
    sp = r.json()["session_propagation"]
    assert sp["logical_session_id"] == "abc"
    sig = r.json()["affinity_signals"]
    assert sig["authorization"] == "PROVIDER_CONTROLLED"
    assert sig["user-agent"] == "RESETTABLE"


def test_sessions_endpoint_empty_then_records(client):
    r = client.get("/api/affinity/sessions")
    assert r.status_code == 200
    assert r.json()["sessions"] == []


class _FakeResp:
    def __init__(self, status, retry_after=None, err_type="RateLimitError"):
        self.status_code = status
        self._ra = retry_after
        self._err = err_type

    @property
    def headers(self):
        h = {}
        if self._ra is not None:
            h["retry-after"] = str(self._ra)
        return h

    def json(self):
        return {"error": {"type": self._err}}


def test_decide_quota_gives_up(monkeypatch):
    monkeypatch.setattr(S, "get_cached_egress", lambda: {"ip": "1.1.1.1"})
    action, _ = S.decide_429_recovery(
        _FakeResp(429, err_type="FreeUsageLimitError"), "m", 1, False, "c", None, {})
    assert action == S.RECOVERY_GIVEUP


def test_decide_direct_429_returns_direct_recovery(monkeypatch):
    monkeypatch.setattr(S, "get_cached_egress", lambda: {"ip": "1.1.1.1"})
    action, _ = S.decide_429_recovery(
        _FakeResp(429, retry_after=5), "m", 1, False, "c", None, {})
    assert action == S.RECOVERY_DIRECT


def test_decide_residential_429_returns_residential_recovery(monkeypatch):
    monkeypatch.setattr(S, "get_cached_egress", lambda: {"ip": "1.1.1.1"})
    action, _ = S.decide_429_recovery(
        _FakeResp(429, retry_after=5), "m", 1, True, "c", None, {})
    assert action == S.RECOVERY_RESIDENTIAL


def test_wired_direct_recovery_changes_dimensions(client, monkeypatch):
    # The recovery engine calls rotate_egress indirectly; patch it so the
    # injected rotation returns a NEW, clean IP.
    monkeypatch.setattr(S, "rotate_egress", lambda reason: (True, "3.3.3.3"))
    monkeypatch.setattr(S, "get_public_ip", lambda: "1.1.1.1")
    # The wired engine validates candidates with a business probe; stub it OK.
    monkeypatch.setattr(S, "run_direct_ip_probe", lambda ip, timeout=8.0: (True, True, 200))

    res = S.affinity_recovery.coordinate("sess-WIRED", "x-opencode-session",
                                         {"x-opencode-session": "sess-WIRED"})
    assert res.success
    assert res.old_ip == "1.1.1.1" and res.new_ip == "3.3.3.3"
    assert res.new_affinity_epoch == res.old_affinity_epoch + 1
    assert res.new_egress_generation == res.old_egress_generation + 1
    assert res.new_content_generation == res.old_content_generation + 1
    assert res.new_client_instance_generation == res.old_client_instance_generation + 1
    assert not S.affinity_quarantine.is_usable("1.1.1.1")
    r = client.get("/api/affinity/sessions")
    ids = [s["logical_session_id"] for s in r.json()["sessions"]]
    assert "sess-WIRED" in ids


def test_wired_recovery_rejects_quarantined_ip(client, monkeypatch):
    S.affinity_quarantine.record_429("4.4.4.4")
    # Rotator hands back the SAME, now-quarantined IP -> must be rejected.
    monkeypatch.setattr(S, "rotate_egress", lambda reason: (True, "4.4.4.4"))
    monkeypatch.setattr(S, "get_public_ip", lambda: "4.4.4.4")
    res = S.affinity_recovery.coordinate("sess-Q", "x-opencode-session", {})
    assert not res.success
    assert res.reason in ("rotation-exhausted", "recovery-deadline")


def test_wired_recovery_rejects_bad_probe_candidate(client, monkeypatch):
    """Section 20: transport-clean but business-tainted candidate must be
    rejected (probe_fn returns business_ok=False)."""
    monkeypatch.setattr(S, "rotate_egress", lambda reason: (True, "5.5.5.5"))
    monkeypatch.setattr(S, "get_public_ip", lambda: "1.1.1.1")
    monkeypatch.setattr(S, "run_direct_ip_probe", lambda ip, timeout=8.0: (True, False, 429))
    res = S.affinity_recovery.coordinate("sess-PROBE-FAIL", "x-opencode-session", {})
    assert not res.success
    assert res.reason == "rotation-exhausted"
    # The candidate that failed its business probe is quarantined too.
    assert not S.affinity_quarantine.is_usable("5.5.5.5")


# --- GPT review: RULE A production guard (immutable policy) ------------------
def test_egress_policy_guard_rejects_residential_to_direct():
    with pytest.raises(S.EgressPolicyViolation):
        S._assert_egress_policy(True, None)  # residential-only + direct -> raise
    # Allowed cases must NOT raise.
    S._assert_egress_policy(True, {"https": "socks5://res"})
    S._assert_egress_policy(False, None)
    S._assert_egress_policy(False, {"https": "x"})


# --- GPT review: 429 classifier golden tests (Section 25) --------------------
@pytest.mark.parametrize("err_type,expected", [
    ("FreeUsageLimitError", "giveup"),
    ("GoUsageLimitError", "giveup"),
    ("BlackUsageLimitError", "giveup"),
    ("RateLimitError", "recoverable"),
    ("upstream_rate_limit", "recoverable"),
])
def test_429_classifier_golden(err_type, expected, monkeypatch):
    monkeypatch.setattr(S, "get_cached_egress", lambda: {"ip": "1.1.1.1"})
    cat, retry, _ = S.classify_upstream_429(_FakeResp(429, retry_after=5, err_type=err_type))
    if expected == "giveup":
        assert cat == "quota"
    else:
        assert cat in ("rate_limit", "upstream_rate_limit")
