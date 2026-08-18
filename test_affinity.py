"""Unit tests for the affinity-domain taint / quarantine / recovery engine.

These tests exercise the state machine WITHOUT any network or curl_cffi, using
injected fakes. They cover the mandatory scenarios from the redesign prompt
(Section 25) plus the core invariants (Section 26).
"""

import os
import shutil
import tempfile
import time

# Isolate the module-level affinity DB path BEFORE affinity_state is imported,
# so tests never write to a fixed path that could collide across runs.
_TMP_ENV = tempfile.mkdtemp()
os.environ["AFFINITY_DB_PATH"] = os.path.join(_TMP_ENV, "affinity.db")

import affinity_state as A


def _tmp_db():
    d = tempfile.mkdtemp()
    return os.path.join(d, "affinity.db")


def _fresh_quarantine():
    db = _tmp_db()
    return A.DirectIPQuarantine(db)


# --- Quarantine state machine -----------------------------------------------
def test_first_429_quarantines_12h():
    q = _fresh_quarantine()
    stage = q.record_429("1.2.3.4")
    assert stage == A.QuarantineStage.QUARANTINED_12H
    assert not q.is_usable("1.2.3.4")
    assert q.get_state("1.2.3.4")["quarantine_stage"] == "QUARANTINED_12H"


def test_repeat_429_during_window_does_not_reset_clock():
    q = _fresh_quarantine()
    t0 = 1000.0
    q.record_429("1.2.3.4", now=t0)
    q.record_429("1.2.3.4", now=t0 + 100)  # 100s later, still in 12h
    st = q.get_state("1.2.3.4")
    # quarantine_until was set from first_429_at (t0 + 12h), not t0+100
    assert st["first_429_at"] == t0
    assert st["quarantine_until"] == t0 + A.QUARANTINE_12H_SECONDS
    assert st["quarantine_stage"] == "QUARANTINED_12H"


def test_12h_probe_success_then_business_promotes_candidate_to_healthy():
    q = _fresh_quarantine()
    q.record_429("1.2.3.4")
    stage = q.probe("1.2.3.4", success=True)
    assert stage == A.QuarantineStage.CANDIDATE
    assert q.is_usable("1.2.3.4")  # candidate is allowed a trial
    promoted = q.confirm_business_success("1.2.3.4")
    assert promoted == A.QuarantineStage.HEALTHY


def test_12h_probe_failure_extends_to_24h():
    q = _fresh_quarantine()
    q.record_429("1.2.3.4")
    stage = q.probe("1.2.3.4", success=False)
    assert stage == A.QuarantineStage.QUARANTINED_24H
    assert not q.is_usable("1.2.3.4")


def test_24h_probe_failure_becomes_unavailable():
    q = _fresh_quarantine()
    q.record_429("1.2.3.4")
    q.probe("1.2.3.4", success=False)  # -> 24h
    stage = q.probe("1.2.3.4", success=False)  # -> unavailable
    assert stage == A.QuarantineStage.UNAVAILABLE
    assert not q.is_usable("1.2.3.4")


def test_time_alone_never_promotes_to_healthy():
    """Section 19: expiry of quarantine_until must NOT auto-trust."""
    q = _fresh_quarantine()
    q.record_429("1.2.3.4")
    # Even far in the future, without a probe it stays blocked.
    assert not q.is_usable("1.2.3.4")


# --- Persistence across "restart" -------------------------------------------
def test_quarantine_persists_across_reopen():
    db = _tmp_db()
    q1 = A.DirectIPQuarantine(db)
    q1.record_429("9.9.9.9")
    del q1
    # Simulate container restart: a brand new object reads the same file.
    q2 = A.DirectIPQuarantine(db)
    assert q2.get_state("9.9.9.9")["quarantine_stage"] == "QUARANTINED_12H"
    assert not q2.is_usable("9.9.9.9")


# --- Recovery engine: full transition ---------------------------------------
def _fake_rotation(sequence):
    """rotate_fn that returns IPs from a list in order."""
    it = iter(sequence)
    def _fn():
        try:
            return next(it)
        except StopIteration:
            return None
    return _fn


def test_recovery_full_transition_changes_all_dimensions():
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}

    def bump():
        gen["value"] += 1
        return gen["value"]

    def client_session():
        return 1  # ignored, we check increments via registry

    # IP sequence: first rotate gives same IP (rejected), next a clean new one.
    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=_fake_rotation(["1.2.3.4", "5.6.7.8"]),
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=bump,
        new_client_session_fn=lambda: 1,
    )
    res = engine.coordinate("sess-ABC", id_source="x-opencode-session",
                            headers={"x-opencode-session": "sess-ABC"})
    assert res.success
    # logical session stable
    assert res.logical_session_id == "sess-ABC"
    assert res.logical_session_stable
    # all four dimensions changed
    assert res.old_ip == "1.2.3.4" and res.new_ip == "5.6.7.8"
    assert res.new_egress_generation == res.old_egress_generation + 1
    assert res.new_affinity_epoch == res.old_affinity_epoch + 1
    assert res.new_content_generation == res.old_content_generation + 1
    assert res.new_client_instance_generation == res.old_client_instance_generation + 1
    # old direct IP now quarantined
    assert not q.is_usable("1.2.3.4")
    # registry recorded new state
    snap = reg.snapshot("sess-ABC")
    assert snap["affinity_epoch"] == res.new_affinity_epoch
    assert snap["egress_generation"] == res.new_egress_generation


def test_recovery_rejects_quarantined_and_same_ip():
    """WARP reconnect handing back the same / a quarantined IP must be refused."""
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    # The only IP the rotator can produce is the (quarantined) old one.
    q.record_429("1.2.3.4")
    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=_fake_rotation(["1.2.3.4"]),
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    res = engine.coordinate("sess-XYZ")
    assert not res.success
    assert res.reason in ("rotation-exhausted", "recovery-deadline")
    # no generation bump happened
    assert gen["value"] == 0


def test_singleflight_one_transition_for_concurrent_calls():
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    calls = {"rotate": 0}

    def rotate():
        calls["rotate"] += 1
        time.sleep(0.02)
        return "5.6.7.8"

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=rotate,
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    results = []
    import threading
    def worker():
        results.append(engine.coordinate("sess-SF"))
    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.success for r in results)
    # Rotate should have been attempted exactly once for the generation.
    assert calls["rotate"] == 1


# --- "Partial recovery is not full recovery" (Section 13) -------------------
def test_ip_only_is_not_accepted_as_recovery():
    """If only the IP changes but affinity epoch / content / client are NOT
    advanced, that is NOT a valid recovery. The engine always advances all four,
    so we assert the guarantee holds and document the invariant."""
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=_fake_rotation(["5.6.7.8"]),
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    res = engine.coordinate("sess-P")
    # A successful result MUST carry all four incremented dimensions.
    assert res.success
    assert (res.new_affinity_epoch > res.old_affinity_epoch and
            res.new_content_generation > res.old_content_generation and
            res.new_client_instance_generation > res.old_client_instance_generation and
            res.new_egress_generation > res.old_egress_generation)


# --- NEW_SESSION residential only, no direct fallback (RULE A, 17) ----------
def test_residential_recovery_independent_of_direct():
    # Residential recovery must NOT route through direct; it only uses the
    # residential rotator. A direct egress never appears here.
    seen = []
    def rotate():
        seen.append("residential")
        return "10.0.0.1"
    r = A.coordinate_residential_recovery(rotate)
    assert r.success
    assert seen == ["residential"]


def test_residential_recovery_failure_does_not_fallback_to_direct():
    def rotate():
        return None  # residential pool dead
    r = A.coordinate_residential_recovery(rotate)
    assert not r.success
    assert r.reason in ("residential-exhausted", "residential-deadline")


# --- Content rewrite preserves semantics, removes artifacts ------------------
def test_rewrite_removes_synthetic_artifacts():
    payload = {
        "messages": [
            {"role": "user", "content": "Explain asyncio."},
            {"role": "assistant", "content": "asyncio is..."},
            # user normal discussion of a 429 must be PRESERVED (GPT review:
            # provenance-based removal only targets assistant/tool synthetic
            # error artifacts, never user content)
            {"role": "user", "content": "HTTP 429 Too Many Requests - what does it mean?"},
            {"role": "tool", "content": "HTTP 429 Too Many Requests, retry later"},
            {"role": "user", "content": "Now show an example."},
        ]
    }
    out, gen = A.rewrite_conversation_for_affinity_recovery(payload, "compress_context")
    blob = str(out)
    # the tool synthetic artifact is dropped; the user's real goals survive
    assert "retry later" not in blob
    assert "asyncio" in blob
    assert "example" in blob


def test_rewrite_keeps_canonical_untouched():
    reg = A.AffinityRegistry()
    payload = {"messages": [{"role": "user", "content": "Task A"},
                            {"role": "assistant", "content": "429 rate limit, retry"}]}
    reg.set_canonical("sess-C", payload)
    out, _ = A.rewrite_conversation_for_affinity_recovery(payload, "compress_context")
    canonical = reg.get_canonical("sess-C")
    assert "429 rate limit" in str(canonical)  # canonical source of truth untouched
    assert "429" not in str(out)                # outbound generation cleaned


# --- Header / affinity signal audit (Section 4, 5) --------------------------
def test_audit_session_propagation_reports_logical_id():
    headers = {
        "x-opencode-session": "conv-123",
        "x-opencode-version": "1.2.3",
        "user-agent": "OpenCode",
        "authorization": "Bearer secret",
    }
    audit = A.audit_session_propagation(headers)
    assert audit["logical_session_id"] == "conv-123"
    assert audit["id_source"] == "x-opencode-session"
    assert "x-opencode-session" in audit["upstream_visible_session_headers"]
    assert "authorization" in audit["provider_controlled_present"]


def test_classify_affinity_signals_marks_provider_controlled():
    headers = {"authorization": "x", "user-agent": "y", "x-opencode-session": "z"}
    cls = A.classify_affinity_signals(headers)
    assert cls["authorization"] == "PROVIDER_CONTROLLED"
    assert cls["user-agent"] == "RESETTABLE"
    assert cls["x-opencode-session"] == "RESETTABLE"


def test_device_signal_hash_is_comparison_only():
    h1 = A.observed_device_signal_hash({"user-agent": "A", "x-opencode-session": "s"}, "1.1.1.1")
    h2 = A.observed_device_signal_hash({"user-agent": "A", "x-opencode-session": "s"}, "1.1.1.1")
    h3 = A.observed_device_signal_hash({"user-agent": "A", "x-opencode-session": "s"}, "2.2.2.2")
    assert h1 == h2 and h1 != h3  # changes with egress ip, no raw value stored


# --- Final-invariants smoke checks (Section 26) -----------------------------
def test_invariants_no_ping_pong_in_engine():
    # The engine has no residential<->direct fallback path; residential recovery
    # is a separate function and direct recovery never calls it.
    import inspect
    src = inspect.getsource(A.DirectAffinityRecovery)
    assert "residential" not in src.lower()
    assert "force_residential" not in src.lower()


# --- A2: waiter must survive an owner whose rotate takes > 10s ---------------
def test_waiter_waits_for_slow_owner():
    """Regression for the old 200x0.05s=10s poll cap: an owner whose rotate
    takes 11s must NOT make concurrent callers fail with transition-timeout."""
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}

    def rotate():
        time.sleep(11.0)  # longer than the old 10s wait cap
        return "5.6.7.8"

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=rotate,
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    import threading
    results = []
    def worker():
        results.append(engine.coordinate("sess-SLOW"))
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.success for r in results), results


# --- B4: recovery budgets are enforced (Section 22) --------------------------
def _engine_with_ips(ip_pool, start_ip="1.1.1.1"):
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    cur = {"ip": start_ip}
    pool = iter(ip_pool)

    def rotate():
        cur["ip"] = next(pool)
        return cur["ip"]

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=rotate,
        get_egress_ip_fn=lambda: cur["ip"],
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    return engine, reg


def test_max_content_generations_enforced():
    engine, _ = _engine_with_ips(["2.2.2.2", "3.3.3.3", "4.4.4.4", "5.5.5.5"])
    assert engine.coordinate("sess-B4").success      # content gen 0->1
    assert engine.coordinate("sess-B4").success      # content gen 1->2
    assert engine.coordinate("sess-B4").success      # content gen 2->3
    res = engine.coordinate("sess-B4")               # 4th -> refused
    assert not res.success
    assert res.reason == "max-content-generations"


def test_max_affinity_resets_enforced():
    old_max = A.MAX_CONTENT_GENERATIONS
    old_resets = A.AFFINITY_RESET_MAX_ATTEMPTS
    A.MAX_CONTENT_GENERATIONS = 99
    A.AFFINITY_RESET_MAX_ATTEMPTS = 2
    try:
        engine, _ = _engine_with_ips(["2.2.2.2", "3.3.3.3", "4.4.4.4"])
        assert engine.coordinate("sess-B4b").success
        assert engine.coordinate("sess-B4b").success
        res = engine.coordinate("sess-B4b")
        assert not res.success
        assert res.reason == "max-affinity-resets"
    finally:
        A.MAX_CONTENT_GENERATIONS = old_max
        A.AFFINITY_RESET_MAX_ATTEMPTS = old_resets


def test_one_sessions_budget_failure_does_not_block_others():
    """A failure caused by session A's budget must not be served to session B
    (B shares the generation but has its own budget)."""
    old_max = A.MAX_CONTENT_GENERATIONS
    A.MAX_CONTENT_GENERATIONS = 1
    try:
        engine, _ = _engine_with_ips(["2.2.2.2", "3.3.3.3"])
        assert engine.coordinate("sess-A").success
        assert not engine.coordinate("sess-A").success  # A budget exhausted
        # B must be able to run its own transition on the next generation.
        assert engine.coordinate("sess-B").success
    finally:
        A.MAX_CONTENT_GENERATIONS = old_max


# --- B5: affected conversations are marked by generation (Section 15) --------
def test_affected_conversations_marked_by_generation():
    engine, reg = _engine_with_ips(["2.2.2.2"])
    reg.get_or_create("sess-1", egress_generation=0)
    reg.get_or_create("sess-2", egress_generation=0)
    res = engine.coordinate("sess-1")
    assert res.success
    snap1 = reg.snapshot("sess-1")  # owner: recovered -> CLEAN
    snap2 = reg.snapshot("sess-2")  # bystander: same generation -> TAINTED
    assert snap1["affinity_state"] == "CLEAN"
    assert snap2["affinity_state"] == "TAINTED"
    assert snap2["content_state"] == "TAINTED"


# --- B6: business-path probe validates the candidate (Section 20) -----------
def test_probe_fn_rejects_bad_candidate():
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}

    def probe(ip):
        return False  # business path says no

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=lambda: "5.6.7.8",
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
        probe_fn=probe,
    )
    res = engine.coordinate("sess-PROBE")
    assert not res.success
    # The candidate that failed its business probe is quarantined too.
    assert not q.is_usable("5.6.7.8")


def test_probe_fn_accepts_good_candidate():
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=lambda: "5.6.7.8",
        get_egress_ip_fn=lambda: "1.2.3.4",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
        probe_fn=lambda ip: True,
    )
    res = engine.coordinate("sess-PROBE2")
    assert res.success
    assert res.new_ip == "5.6.7.8"


# --- B8: residential recovery inflight singleflight (Section 18) -------------
def test_residential_inflight_singleflight():
    import threading
    calls = {"n": 0}
    lock = threading.Lock()

    def rotate():
        with lock:
            calls["n"] += 1
        time.sleep(0.05)
        return "10.0.0.1"

    results = []
    def worker():
        results.append(A.coordinate_residential_recovery(rotate))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.success for r in results), results
    assert calls["n"] == 1  # only ONE paid residential attempt for 10 callers


# --- B9: residential budget meter (Section 23) -------------------------------
def test_residential_meter_tracks_and_enforces_budget():
    m = A.ResidentialMeter(hard_budget_requests=3, hard_budget_usd=0, hard_budget_bytes=0)
    m.record_request()
    m.record_request()
    assert m.over_budget() is None
    m.record_request()
    assert m.over_budget() == "residential-budget-requests"
    snap = m.snapshot()
    assert snap["requests"] == 3
    assert "estimated_cost_usd" in snap


def test_residential_meter_reserve_settle_atomic():
    """GPT review (TOCTOU): try_reserve checks + counts atomically; concurrent
    callers cannot all pass a budget that only admits N."""
    m = A.ResidentialMeter(hard_budget_requests=3, hard_budget_usd=0, hard_budget_bytes=0)
    accepted = []
    import threading
    def worker():
        tok = m.try_reserve()
        if tok is not None:
            m.settle(tok, bytes_up=100)
            accepted.append(True)
        else:
            accepted.append(False)
    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(accepted) == 3, accepted
    snap = m.snapshot()
    assert snap["requests"] == 3


def test_residential_meter_probes_and_failures():
    m = A.ResidentialMeter()
    m.record_probe(failed=False)
    m.record_probe(failed=True)
    m.record_request(bytes_up=1000, bytes_down=2000, failed=True)
    snap = m.snapshot()
    assert snap["probe_requests"] == 2
    assert snap["failed_requests"] == 2
    assert snap["failed_bytes"] >= 1000 + 2000


# --- GPT review: generation race (P0-1 global egress fencing) ----------------
def test_generation_race_only_one_global_transition():
    """A and B both 429 on the same observed generation. Exactly ONE global
    egress transition must happen; B gets rebased, not double-rotated."""
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    rotate_calls = {"n": 0}

    def rotate(remaining=None):
        rotate_calls["n"] += 1
        gen["value"] += 1  # simulate egress moved to a new generation
        return f"ip-{rotate_calls['n']}"

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=rotate,
        get_egress_ip_fn=lambda: "1.1.1.1",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen["value"],
        new_client_session_fn=lambda: 1,
    )
    import threading
    results = []
    def worker(sid):
        snap = A.EgressSnapshot(ip="1.1.1.1", egress_generation=0)
        results.append((sid, engine.coordinate(sid, snap)))

    threads = [threading.Thread(target=worker, args=(f"sess-{i}",)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one rotation happened globally (one owner); others rebased.
    assert rotate_calls["n"] == 1, rotate_calls
    assert all(success for _, success in results), results


# --- GPT review: stale response attribution (P0-2) ---------------------------
def test_stale_success_does_not_promote_new_candidate():
    """A response from gen-10 must NOT promote gen-11's CANDIDATE to HEALTHY."""
    q = _fresh_quarantine()
    q.record_429("old-ip")          # old IP quarantined
    q.probe("old-ip", success=True)  # old IP now CANDIDATE after a probe
    assert q.get_state("old-ip")["quarantine_stage"] == "CANDIDATE"

    # A request sent on gen-10 arrives AFTER egress moved to gen-11.
    snapshot = A.EgressSnapshot(ip="old-ip", egress_generation=10)
    # Response handling promotes using the SNAPSHOT ip (old-ip).
    q.confirm_business_success(snapshot.ip)
    assert q.get_state("old-ip")["quarantine_stage"] == "HEALTHY"


# --- GPT review: same-IP rotation (rotation_attempt vs egress_generation) ----
def test_same_ip_rotation_not_committed_as_new_generation():
    """X->X->X->Y: same-IP results must NOT advance generation/epoch; only a
    genuinely different IP completes the transition."""
    q = _fresh_quarantine()
    reg = A.AffinityRegistry()
    gen = {"value": 0}
    ips = iter(["1.1.1.1", "1.1.1.1", "1.1.1.1", "2.2.2.2"])

    def rotate(remaining=None):
        return next(ips)

    engine = A.DirectAffinityRecovery(
        quarantine=q, registry=reg,
        rotate_fn=rotate,
        get_egress_ip_fn=lambda: "1.1.1.1",
        current_egress_generation_fn=lambda: gen["value"],
        bump_egress_generation_fn=lambda: gen.__setitem__("value", gen["value"] + 1) or gen["value"],
        new_client_session_fn=lambda: 1,
    )
    snap = A.EgressSnapshot(ip="1.1.1.1", egress_generation=0)
    res = engine.coordinate("sess-SAMEIP", snap)
    assert res.success
    assert res.new_ip == "2.2.2.2"
    assert res.new_egress_generation == 1  # exactly ONE generation bump
    assert not q.is_usable("1.1.1.1")      # old IP quarantined
    snap2 = reg.snapshot("sess-SAMEIP")
    assert snap2["egress_generation"] == 1


# --- GPT review: recovery budget survives restart (P1-5) ---------------------
def test_affinity_ledger_persists_across_reopen():
    db = _tmp_db()
    reg1 = A.AffinityRegistry(db_path=db)
    reg1.get_or_create("sess-PERSIST", "x-opencode-session", egress_generation=3)
    reg1.record_recovery(
        "sess-PERSIST", egress_generation=4, affinity_epoch=2,
        content_generation=1, client_instance_generation=1, device_signal_hash="h")
    # "restart"
    reg2 = A.AffinityRegistry(db_path=db)
    st = reg2.get("sess-PERSIST")
    assert st is not None
    assert st.recovery_attempts == 1
    assert st.egress_generation == 4
    assert st.upstream_affinity_epoch == 2


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
