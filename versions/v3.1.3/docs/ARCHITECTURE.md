# 核心架构（ARCHITECTURE）

本文档详解 `affinity_state.py`（核心引擎）与 `server.py`（集成层）的设计。

---

## 1. 分层

```
┌─────────────────────────────────────────────────────┐
│ server.py（FastAPI 集成层）                            │
│  - capture_egress_snapshot()  ▸ 出站前固化快照          │
│  - ensure_ready()             ▸ 数据面消费 taint        │
│  - _assert_egress_policy()    ▸ RULE A 生产 guard       │
│  - run_direct_recovery_async()▸ async singleflight      │
│  - decide_429_recovery()      ▸ 429 三分支决策           │
│  - _prepare_stream()          ▸ 流式 commit 前预检       │
└─────────────────────────────────────────────────────┘
┌─────────────────────────────────────────────────────┐
│ affinity_state.py（核心引擎，stdlib-only）             │
│  DirectIPQuarantine  ▸ 隔离状态机（SQLite+WAL 持久化）   │
│  AffinityRegistry    ▸ 会话 ledger（SQLite 持久化）     │
│  DirectAffinityRecovery ▸ 全局 generation 收口恢复引擎   │
│  ResidentialMeter    ▸ 住宅计费/预算（reserve/settle）  │
│  内容重写 / 信号审计 / EgressSnapshot                  │
└─────────────────────────────────────────────────────┘
```

---

## 2. EgressSnapshot（P0-2：消灭 TOCTOU）

请求**发出时**固化的不可变快照：

```python
@dataclass(frozen=True)
class EgressSnapshot:
    ip: Optional[str]          # 尽力而为（cache 可能滞后）
    egress_generation: int     # 权威：发出时 egress_generation
    affinity_epoch: int
    client_instance_generation: int
    content_generation: int
    route: str                 # "direct" | "residential"
```

**为什么必须**：若响应到达时读"当前 IP"归属，会错：
- T0 请求 B（IP=X, gen=10）发出 → T1 A 429 触发 rotate（IP=Y, gen=11）→ T3 B 返回 200，此时读当前 IP=Y 并 `confirm_business_success(Y)` → **错误升级**。
- 旧 gen 迟到 429 也可能误隔离新 IP。

**正确做法**：429 → `quarantine(snapshot.ip)`；业务成功 → `confirm_business_success(snapshot.ip)`。

---

## 3. 全局 Egress Transition 收口（P0-1）

WARP rotation 是**全局副作用**，不是会话级。429 storm 下若 A、B 各 rotate 一次 → X→Y→Z 把预算瞬间耗完。

**设计**：singleflight key = **observed_generation**（来自调用者 snapshot），不是 session id。

```
coordinate(session_id, snapshot):
    if snapshot.egress_generation < current_gen:
        # 世界已前进：别人完成了全局 transition
        quarantine(snapshot.ip)          # 自己的旧 IP 仍要隔离
        rebase(session_id → current_gen) # 对齐新 gen，不 rotate
        return REBASE_ONTO_CURRENT
    # 否则：本 gen 的全局 singleflight（owner 旋转，waiter join）
```

**所有能改变公网出口的代码只有一个入口**：`DirectAffinityRecovery`（coordinate 恢复 + manual_rotate 手动），`/rotate` 端点也走 `manual_rotate()`（同一把锁 + same-IP/隔离校验）。

---

## 4. DirectIPQuarantine 状态机（RULE B）

```
首次 429 ──► QUARANTINED_12H ──12h 后受控 probe──► 成功 ──► CANDIDATE ──真实业务成功──► HEALTHY
                                          │
                                          └─ 失败 ──► QUARANTINED_24H（first_429_at+24h 绝对时间）
                                                         │
                                                         ├─ probe 成功 ──► CANDIDATE
                                                         └─ probe 失败 ──► UNAVAILABLE（永不自动恢复）
```

**不变量**：
- 时间到期**绝不**自动 HEALTHY（必须 probe 成功）
- 24h 用 `first_429_at + 24h`（绝对），**不是** probe 失败时间 + 24h（链式 = 36h，偏离规则）
- 状态迁移用 **CAS**（`WHERE quarantine_stage=?` + rowcount），防并发双赢
- 持久化 SQLite + WAL（共享 volume），容器重启隔离保留

---

## 5. 恢复引擎五维提交（亲和纪元重置）

成功恢复必须**同时**改变：

| 维度 | 语义 |
|------|------|
| 新 IP | `rotate()` 返回 ≠ 旧 IP 且未被隔离且 probe 通过 |
| `egress_generation + 1` | 全局出口世代 |
| `affinity_epoch + 1` | upstream 亲和纪元 |
| `client_instance_generation + 1` | 新 HTTP client / 连接池 |
| `content_generation + 1` | outbound 内容重写（canonical 不变） |

`logical_session_id`（OpenCode 会话）**保持不变**。

**旋转拒绝条件**（缺一不可）：candidate == old_ip（same-IP 不产生新 gen）、candidate 处于隔离、业务 probe 失败（candidate 立即 quarantine 12h）。

---

## 6. 预算与上限（Section 22）

| 上限 | 默认 | 语义 |
|------|------|------|
| `DIRECT_ROTATION_MAX_ATTEMPTS` | 6 | 单次恢复旋转次数 |
| `AFFINITY_RESET_MAX_ATTEMPTS` | 4 | 每会话亲和重置次数（ledger 持久化） |
| `MAX_CONTENT_GENERATIONS` | 3 | 每会话内容代数（ledger 持久化） |
| `TOTAL_RECOVERY_DEADLINE_MS` | 180000 | 单次恢复期限（monotonic，传入 rotate_fn） |

超限 → `RecoveryResult(False, "max-content-generations"/"max-affinity-resets"/"recovery-deadline")` → handler 返回 503 `direct_recovery_failed`。

**失败结果只被同会话复用**，不污染同 generation 的其他会话（其他会话可另起 transition）。

---

## 7. 数据面消费 taint（P0-3）

`mark_tainted_by_generation(gen)` 只是写入；真正阻止旧亲和发送的是 **`ensure_ready()`**：

```
direct outbound 前（3 handler 每个 attempt）：
    snapshot = capture_egress_snapshot(...)
    ready = engine.ensure_ready(session_id, snapshot)
    if not ready:   # tainted 或绑定旧 gen
        payload = rewrite(...)   # 重写 outbound 内容
        # 会话已 rebase 到当前 gen，才允许发送
```

---

## 8. async singleflight（P1-4）

引擎的 `threading.Event` waiter 在 429 storm 下每个等待请求占一个 executor 线程 → 线程池打满 = 假死。

server 层包装 `run_direct_recovery_async()`：
- **owner**：`await asyncio.to_thread(coordinate)`（唯一占线程者）
- **waiter**：`await future`（不占线程，共享同一 `asyncio.Future`）

---

## 9. 会话 ledger（P1-5）

`AffinityRegistry(db_path=affinity.db)` 持久化 `affinity_sessions` 表：
`logical_session_id / id_source / affinity_epoch / egress_generation / content_generation / client_instance_generation / affinity_state / content_state / recovery_attempts / first_429_at / observed_device_signal_hash`

**重启保留**：恢复预算、epoch、taint 状态。否则 restart 就是绕过预算的手段。

---

## 10. 关键数据流（direct 429 恢复）

```
handler 429 → decide_429_recovery(quota→giveup / residential→住宅恢复 / direct→继续)
  → run_direct_recovery_async(snapshot, conv_id, ...)
      → engine.coordinate(sid, snapshot)      # 全局 generation 收口
          ├─ observed_gen < current_gen → rebase（不 rotate）
          ├─ 预算检查 → quarantine(snapshot.ip) → mark_tainted_by_generation
          ├─ rotate（deadline=monotonic+remaining；same-IP/隔离/probe 拒绝）
          └─ 五维 commit → registry.record_recovery（+reset_attempts，持久化）
  → 成功：handler 重写 payload（content_generation+1）→ retry
  → 失败：503 direct_recovery_failed
```
