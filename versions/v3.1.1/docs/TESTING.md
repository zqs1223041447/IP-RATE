# 测试说明（TESTING）

测试套件 **51/51 通过**。分两层：引擎单元测试（无需网络/依赖）+ 服务集成测试（FastAPI TestClient，mock 外部调用）。

---

## 1. 运行方法

```bash
# 全量
python -m pytest test_affinity.py test_server_smoke.py -q

# 单独
python -m pytest test_affinity.py -v          # 引擎单元测试
python -m pytest test_server_smoke.py -v      # 服务集成测试
```

**依赖**：`pytest`、`fastapi`、`httpx`、`curl_cffi`、`prometheus_client`、`uvicorn`（`pip install -r requirements.txt` + 测试包）。
测试**不需要** Docker、真实上游、WARP——`test_server_smoke.py` 用 `http://test.local` 作为 upstream 并打桩网络调用。

---

## 2. 测试矩阵

### 2.1 隔离状态机（test_affinity.py）
| 场景 | 测试 |
|------|------|
| 首 429 → QUARANTINED_12H | `test_first_429_quarantines_12h` |
| 窗口内重复 429 不重置时钟 | `test_repeat_429_during_window_does_not_reset_clock` |
| 12h probe 成功 → CANDIDATE → 业务成功 → HEALTHY | `test_12h_probe_success_then_business_promotes_candidate_to_healthy` |
| 12h probe 失败 → 延 24h | `test_12h_probe_failure_extends_to_24h` |
| 24h probe 失败 → UNAVAILABLE | `test_24h_probe_failure_becomes_unavailable` |
| 时间到期不自动信任 | `test_time_alone_never_promotes_to_healthy` |
| 跨重启持久化 | `test_quarantine_persists_across_reopen` |

### 2.2 恢复引擎
| 场景 | 测试 |
|------|------|
| 五维全变完整恢复 | `test_recovery_full_transition_changes_all_dimensions` |
| same/隔离 IP 拒绝 | `test_recovery_rejects_quarantined_and_same_ip` |
| 并发 singleflight（1 次 rotate） | `test_singleflight_one_transition_for_concurrent_calls` |
| 慢 owner 等待（>10s） | `test_waiter_waits_for_slow_owner` |
| 恢复上限（content/reset/跨会话） | `test_max_content_generations_enforced` 等 |
| 受影响会话按 gen 标记 | `test_affected_conversations_marked_by_generation` |
| probe 校验 candidate | `test_probe_fn_rejects/accepts_good_candidate` |
| **generation race（GPT）** | `test_generation_race_only_one_global_transition` |
| **stale success 不升级新候选（GPT）** | `test_stale_success_does_not_promote_new_candidate` |
| **same-IP 不产生新 gen（GPT）** | `test_same_ip_rotation_not_committed_as_new_generation` |
| **ledger 跨重启（GPT）** | `test_affinity_ledger_persists_across_reopen` |

### 2.3 住宅与计费
| 场景 | 测试 |
|------|------|
| 住宅恢复独立于 direct | `test_residential_recovery_independent_of_direct` |
| 住宅失败不 fallback direct | `test_residential_recovery_failure_does_not_fallback_to_direct` |
| 住宅 inflight singleflight | `test_residential_inflight_singleflight` |
| 计费累加/超限 | `test_residential_meter_tracks_and_enforces_budget` |
| **reserve/settle 原子性（GPT）** | `test_residential_meter_reserve_settle_atomic` |

### 2.4 内容重写与审计
| 场景 | 测试 |
|------|------|
| 合成物删除（assistant/tool）+ user 保留 | `test_rewrite_removes_synthetic_artifacts` |
| canonical 永不重写 | `test_rewrite_keeps_canonical_untouched` |
| session 传播审计 | `test_audit_session_propagation_reports_logical_id` |
| 信号分类（PROVIDER_CONTROLLED 等） | `test_classify_affinity_signals_marks_provider_controlled` |
| device signal hash 比较 | `test_device_signal_hash_is_comparison_only` |

### 2.5 服务集成（test_server_smoke.py）
| 场景 | 测试 |
|------|------|
| /metrics affinity 块 | `test_metrics_exposes_affinity_block` |
| quarantine/probe 端点（强制+真实） | `test_quarantine_and_probe_endpoints` |
| audit 端点 | `test_audit_endpoint_classifies_signals` |
| sessions 端点 | `test_sessions_endpoint_empty_then_records` |
| 429 决策三分支 | `test_decide_*` |
| wired 引擎五维 / 拒绝 | `test_wired_*` |
| **RULE A guard（GPT）** | `test_egress_policy_guard_rejects_residential_to_direct` |
| **429 classifier ×5 参数化（GPT）** | `test_429_classifier_golden` |

---

## 3. 测试隔离说明

- `test_affinity.py` 每个测试用独立临时 SQLite（`tempfile.mkdtemp`），互不污染
- `test_server_smoke.py` 在 import server **之前**设置 `METRICS_DB_PATH`/`AFFINITY_DB_PATH` 到临时目录，并打桩 `get_public_ip`/`rotate_egress`/`run_direct_ip_probe`
- 全部测试无需真实网络；耗时约 90s（含 slow-owner 11s 用例）

---

## 4. 新增/修改测试的约定

- 引擎行为改动 → 加 `test_affinity.py` 单测（纯 fake，不依赖 server）
- 服务接线改动 → 加 `test_server_smoke.py` 集成测试
- 覆盖 GPT 审查不变量时，在测试名标注 `# GPT` 便于追溯
- 断言"没有 fallback"类场景，统一检查 direct/warp 调用计数为 0
