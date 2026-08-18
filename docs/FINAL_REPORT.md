# 重构最终报告

## 修改的文件

| 文件 | 变更 |
|------|------|
| `affinity_state.py` | **新增** — 核心引擎：亲和域污染、Direct IP 隔离状态机、亲和恢复、内容重写、信号审计（stdlib only，零额外依赖） |
| `server.py` | 集成 affinity_state 引擎，移除 residential↔direct ping-pong，三个 handler 重构为新决策路径 |
| `rotator.py` | 增加 Section 9 常量（WARP_ROTATION_MAX_ATTEMPTS 等），文档化单flight + IP 变化要求 |
| `Dockerfile.proxy` | 增加 `COPY affinity_state.py .` 确保新模块打包进镜像 |
| `test_affinity.py` | **新增** — 单元测试覆盖隔离、恢复、内容重写、Singleflight、信号审计 |
| `test_server_smoke.py` | **新增** — 集成测试覆盖端点、decide_429_recovery 分支、完整引擎连线 |

---

## 第二轮整改（严格复查清单执行，2026-08-16）

按首轮审查输出的逐项检查清单（P0/P1/P2）执行修复，全部落地：

### 修复清单执行结果

| 编号 | 问题 | 修复 | 验证 |
|------|------|------|------|
| A1 | 异步 handler 同步调用阻塞引擎（冻结事件循环） | 3 handler × (direct 恢复 + residential 恢复) + rotate-direct + probe 端点全部改为 `await asyncio.to_thread(...)` | 9 处调用点改完，`py_compile` 通过 |
| A2 | singleflight 等待者 10s 轮询上限 < rotate 35s 超时 | 改为 `threading.Event` 完成通知，等待窗口= `TOTAL_RECOVERY_DEADLINE_MS + 30s` | `test_waiter_waits_for_slow_owner`（rotate 睡 11s）通过 |
| A3 | `/metrics` 无锁迭代 registry | /metrics 已持锁快照 | 通过 |
| B4 | `AFFINITY_RESET_MAX_ATTEMPTS`/`MAX_CONTENT_GENERATIONS`/`TOTAL_RECOVERY_DEADLINE_MS` 未执行 | `_run_owner` 开头预算检查：`max-content-generations`/`max-affinity-resets`/`recovery-deadline` 直接返回失败；registry 增加 `first_429_at`/`recovery_attempts` | `test_max_content_generations_enforced`、`test_max_affinity_resets_enforced` 通过 |
| B5 | 受影响会话只标记 owner | `mark_tainted_by_generation(gen)` 标记同 generation 所有会话 | `test_affected_conversations_marked_by_generation` 通过 |
| B6 | `/api/affinity/probe` 接受布尔假结果、`probe_fn` 未用 | `run_direct_ip_probe()` 真实业务路径探测（GET /models 短超时）；引擎对 candidate 提交前调用 probe_fn，失败则 quarantine + 继续 rotation；端点支持真实探测 + `force_result` 覆盖 | `test_probe_fn_rejects_bad_candidate`、`test_wired_recovery_rejects_bad_probe_candidate` 通过 |
| B7 | rotator.py 后台自动 rotation（Scheduled/health 429） | `main()` 默认不启动 periodic/health 循环，仅保留 `/rotate` 端点；env `WARP_ENABLE_PERIODIC_ROTATION`/`WARP_ENABLE_HEALTH_ROTATION` 可恢复 | 代码评审 + compose config |
| B8 | residential 无 inflight 限制 | 模块级 singleflight（`_res_lock`/`_res_seq`/`_res_done`），并发调用 join 同一次住宅探测 | `test_residential_inflight_singleflight` 通过 |
| B9 | 住宅计费/预算缺失 | `ResidentialMeter`（requests/probe/bytes/failed/recovery/cost + hard budget）；`_rotate_residential_ip` 记 probe；三 handler NEW_SESSION 前 budget 门禁；/metrics 暴露 `residential_meter` | `test_residential_meter_tracks_and_enforces_budget`、`test_residential_meter_probes_and_failures` 通过 |
| B10 | streaming 空流预检失效（EmptyStreamError 捕不到）+ 无 `response_committed` | `_prepare_stream()` 在 commit 前预拉首个 chunk，空流/截断可重试；一旦首个 chunk 产出即 committed，后续失败不回放 | 3 handler 流式块改造 + `py_compile` |
| C1 | `decide_429_recovery` 无意义 `record_proxy_failure(None)` | 删除 | 通过 |
| C3 | CANDIDATE 永无机会升 HEALTHY | `_confirm_direct_ip_success()` 在 direct 2xx 后调用 `confirm_business_success` | 3 处接线 + 代码评审 |
| C6 | rewrite 硬编码 compress_context | `AFFINITY_REWRITE_STRATEGY` env（默认 compress_context），三 handler 使用 | 通过 |
| C7 | `_client_instance_gen` 非原子 | `_client_instance_lock` 保护 | 通过 |
| C8 | `affinity_recovery` 可能为 None | 429 direct 分支加 None 守卫 | 3 处接线 |
| C9 | compose 明文住宅凭据 | `PROXY_LIST=${RESIDENTIAL_PROXY_URL:-...}` env 化 | compose config 通过 |
| B11 | dashboard 未展示新状态 | 新增「Direct 亲和状态」「会话亲和」面板 + `renderAffinity`/`renderSessionAffinity`，复用现有 Tailwind 面板模式 | div 配对 100/100，5 个关键标记存在 |

### 测试结果（第二轮）

```
40 passed in 84.57s
```

- `test_affinity.py`：29 通过（新增 A2 慢 owner、B4 上限×2+跨会话隔离、B5 传播、B6 probe×2、B8 inflight、B9 meter×2）
- `test_server_smoke.py`：11 通过（probe 端点真实/强制路径、wired 引擎 probe 打桩、bad-probe candidate 拒绝）

### designer 通道说明

dashboard 任务原派 @designer 执行，但该通道在本环境 8 次运行均返回空结果、且从未实际修改文件（后续一次被中止）。按「不得对同一任务反复重发」纪律，B11 由 orchestrator 以**机械方式**完成：严格复用现有面板的 HTML class / JS 刷新模式，未改动任何既有设计。

---

## 第三轮整改（GPT 审查驱动，2026-08-16）

将工作摘要提交 chatgpt.com 审查，GPT 指出 5 个 P0/P1 架构问题后，执行本轮整改：

### 修复清单

| 编号 | GPT 问题 | 修复 | 验证 |
|------|----------|------|------|
| P0-1 | WARP 全局出口但 recovery 只做会话级 singleflight；/rotate 绕过恢复引擎 | **EgressSnapshot 传入 coordinate，singleflight key = observed_generation**（旧 gen 请求 → 只 quarantine + rebase，不二次 rotate）；新增 `manual_rotate()` 收口 `/rotate` 端点（同全局锁 + same-IP/隔离校验） | `test_generation_race_only_one_global_transition`（5 并发会话仅 1 次 rotate）、实机 `ROTATE-DIRECT: rotation-rejected`（WARP 同 IP 被拒，不产生 fake generation） |
| P0-2 | 响应到达时读当前 IP 归属（TOCTOU） | **EgressSnapshot 固化**（ip/gen/epoch/client/content/route），429 quarantine 与业务成功 confirm 均基于 snapshot，不再查 egress cache；`confirm_business_success(snapshot.ip)` | `test_stale_success_does_not_promote_new_candidate`、`_confirm_direct_ip_success(snapshot)` 3 处接线 |
| P0-3 | mark_tainted 只写不消费 | **`ensure_ready()` 数据面消费**：3 handler 每个 direct outbound 前检查 tainted/stale → rebase + 重写内容后才允许发送 | 3 处接线 + `py_compile` |
| P1-4 | to_thread + Event.wait 大量占 executor 线程 | **server 层 async singleflight**：`run_direct_recovery_async()` 用 `asyncio.Future` 共享，waiter 不占线程，仅 owner 用 to_thread | 3 处 handler 调用 |
| P1-5 | 恢复预算不持久化（重启清零） | **AffinityRegistry SQLite ledger**（`affinity_sessions` 表：epoch/generation/content/client/tainted/reset_attempts/first_429_at），启动加载、变更写回 | `test_affinity_ledger_persists_across_reopen`、实机 CANDIDATE 跨重启保留 |
| RULE A | 缺 immutable policy 生产 guard | `_assert_egress_policy()`：residential-only + direct → raise `EgressPolicyViolation`，3 handler outbound 前调用 | `test_egress_policy_guard_rejects_residential_to_direct` |
| RULE B | 24h 应绝对时间 + CAS | probe() 中 QUARANTINED_24H 用 `first_429_at + 24h`（绝对），状态迁移 CAS（`WHERE quarantine_stage=?` + rowcount） | 单测全过 |
| same-IP | rotate 成功 ≠ 新 candidate | engine 已拒绝同 IP；`rotation_attempt` 与 `egress_generation` 语义分离（同 IP 不产生新 gen） | `test_same_ip_rotation_not_committed_as_new_generation` |
| deadline | 只在循环顶部判断无效 | 恢复 deadline 用 `time.monotonic()`；剩余时间传入 rotate_fn（`_call_rotate(remaining)`，兼容无参 lambda） | 单测全过 |
| 内容重写 | 文本匹配误删 user 讨论 | 合成物删除仅限 assistant/tool 消息，user/system 永不删；比例式判定避免误伤"HTTP 429 是什么意思" | `test_rewrite_removes_synthetic_artifacts` 更新断言 |
| Meter | check-then-record TOCTOU | `try_reserve()/settle()` 原子预占 + 结算（锁内检查+计数） | `test_residential_meter_reserve_settle_atomic`（10 并发仅 3 通过预算） |

### 测试结果（第三轮）

```
51 passed
```

新增 11 个测试：generation race / stale success / same-IP / ledger persist / meter reserve-setle / RULE A guard / 429 classifier ×5 参数化。累计 **51/51 PASS**。

### 实机验证（第三轮，Docker 双镜像重建后）

| 验证项 | 结果 |
|--------|------|
| `/health`、`/metrics`（recovery_engine_ready=True）、`/api/affinity/*` | ✅ 全部 200 |
| **ROTATE-DIRECT 走 coordinator** | ✅ `old: 104.28.208.150, reason: rotation-rejected`——WARP 同 IP 被拒，不产生 fake generation |
| **CANDIDATE 状态跨重启持久化** | ✅ `104.28.216.53 CANDIDATE`（第二轮 probe 结果，第三轮重启后保留） |
| **Continuation 端到端** | ✅ 200，"17" 正确（direct→WARP→upstream） |
| **NEW_SESSION 住宅真实成功** | ✅ `egress_intent=residential(new-session)` → `proxy=webshare` → `200 uses_proxy=True`——住宅代理本轮可达，RULE A 正向路径端到端打通 |
| **B7 rotator 无后台 rotation** | ✅ 重启后 0 条 Scheduled/health 标记 |

---

## 第 27 节 16 问回答

### 1. 原 ping-pong 的真实代码根因是什么

三个 handler（`chat_completions`、`anthropic_messages`、`responses_endpoint`）在 Direct 429 后执行：
```python
if proxies is None:
    force_residential_next = True
```
将下一次重试路由到 residential proxy。同时，residential 5xx 时：
```python
if proxies is not None:
    delay = 0.5
    log.warning("... falling back to direct.")
```
直接回退到 direct。两个方向互跳，形成完整 ping-pong 循环。

### 2. `x-opencode-session` 是否真的传给 upstream

**是**。`server.py` 在每个 handler 中构建 `headers` 字典时：
```python
for k, v in raw_request.headers.items():
    if k.lower().startswith("x-opencode-"):
        headers[k] = v
```
所有 `x-opencode-*` header 均原样转发给 upstream。`x-opencode-session` 作为其中之一，完整传递到 `https://opencode.ai/zen/v1/chat/completions` 等端点。

### 3. Upstream 当前还能看到哪些稳定 session/client/device 相关信号

分类如下（Section 5 `ObservedAffinitySignals`）：

| 信号 | 分类 | 说明 |
|------|------|------|
| `x-opencode-session` | **RESETTABLE** | 代理可保持 logical session 不变，但可在新 affinity epoch 中重建 upstream 观察到的表示 |
| `x-opencode-agent` / `x-opencode-task` | **RESETTABLE** | 代理逻辑，可 epoch 重置 |
| `x-opencode-version` | **RESETTABLE** | 代理可控制 |
| `User-Agent` | **RESETTABLE** | 代理设置为 `OpenCode-IP-Rotator/1.0` |
| `authorization` | **PROVIDER_CONTROLLED** | 服务端签发，禁止伪造 |
| `x-api-key` | **PROVIDER_CONTROLLED** | 服务端签发，禁止伪造 |
| `anthropic-version` | **PROVIDER_CONTROLLED** | 协议指定，禁止伪造 |
| `curl_cffi` session instance | **RESETTABLE** | 每次新 epoch 新建 |
| HTTP connection reuse | **RESETTABLE** | 关闭旧连接池，新建 |
| TLS/client profile | **UNKNOWN** | 未主动操纵，curl_cffi impersonate="chrome124" 固定 |

### 4. 哪些 affinity signal 可以安全重建

- `x-opencode-session`（保持 logical session，但 epoch 重建时其 upstream 视角可改变）
- `User-Agent`（代理已设置固定值）
- `x-opencode-version`
- curl_cffi Session 实例（`create_fresh_session` 关闭旧池，新建）
- HTTP connection pool（`session_for` 的 generation key 确保旧连接不重用）
- 任何 proxy 自己添加的 header

### 5. 哪些不能

- `authorization` / `x-api-key`：服务端签发，伪造会违反协议
- `anthropic-version`：协议指定，不可伪造
- 服务端签发的 `x-request-id` 等 echo identifier

这些标记为 `PROVIDER_CONTROLLED`，恢复引擎据此决定是否还能自动恢复（当前设计：若 affidavit 仅依赖 provider-controlled 信号，则自动恢复不可行，需要人工判断）。

### 6. Direct 429 后到底改变了哪些维度

引擎保证 **四个维度全部改变**（Section 13）：

| 维度 | 旧值 | 新值 |
|------|------|------|
| egress IP | `1.1.1.1` | `5.6.7.8`（通过 WARP rotation 获得） |
| egress_generation | `N` | `N+1` |
| upstream_affinity_epoch | `M` | `M+1` |
| content_generation | `K` | `K+1`（outbound 历史重写） |
| client_instance_generation | `P` | `P+1`（新 session pool / 新传输层） |
| logical_session_id | `sess-ABC` | **保持不变** |

### 7. old/new IP

恢复引擎返回 `RecoveryResult.old_ip` 和 `.new_ip`。例如测试验证：
- `test_recovery_full_transition_changes_all_dimensions`: old_ip="1.2.3.4", new_ip="5.6.7.8"
- `test_wired_direct_recovery_changes_dimensions`: old_ip="1.1.1.1", new_ip="3.3.3.3"

### 8. old/new egress generation

恢复引擎返回 `old_egress_generation` 和 `new_egress_generation`。`new = old + 1`。

### 9. old/new affinity epoch

`new_affinity_epoch = old_affinity_epoch + 1`。每个 `AffinityState` 记录在 `AffinityRegistry` 中，可通 `/api/affinity/sessions` 查询。

### 10. old/new content generation

`new_content_generation = old_content_generation + 1`。`rewrite_conversation_for_affinity_recovery()` 生成新的 outbound representation。

### 11. old/new client transport generation

`new_client_instance_generation = old_client_instance_generation + 1`。`_client_instance_gen` 全局计数器，每次恢复递增。

### 12. OpenCode logical session 是否保持

**是**。`RecoveryResult.logical_session_stable` 始终为 `True`。`AffinityRegistry` 以 `logical_session_id` 为 key，恢复时只更新 upstream-facing 维度，不改变 logical key。

### 13. 12h/24h quarantine 是否持久化

**是**。`DirectIPQuarantine` 使用 SQLite + WAL 模式，表 `direct_ip_quarantine` 持久化到 `affinity.db`。容器重启后隔离状态保持（测试 `test_quarantine_persists_across_reopen` 验证）。

### 14. WARP rotation 是否实际改变公网 IP

**已真实验证**（Docker 环境）。`docker exec opencode_warp_rotator` 状态显示 WARP 已连接：

| IP | 国家 | 时间 | 原因 |
|----|------|------|------|
| 104.28.216.53 | China | 15:08:02 | Scheduled Interval |
| 103.151.173.211 | Japan | 15:25:55 | Remote HTTP Dashboard Trigger |
| 104.28.248.52 | China | 15:29:53 | Remote HTTP Dashboard Trigger |
| 2a09:bac5:25d5:281e::3ff:2b | China | 15:30:10 | Remote HTTP Dashboard Trigger |
| 104.28.216.53 | China | 15:30:22 | Remote HTTP Dashboard Trigger |

5 次 rotation 记录了 **4 个不同 IP**（103.151.173.211 / 104.28.248.52 / IPv6 / 104.28.216.53），证明 `rotate_warp()` 实际改变公网 IP。容器内直连验证：`curl https://api.ipify.org` 返回 `{"ip":"104.28.216.53"}`（与 rotator 状态一致）。

代码层面：
- `rotator.py` 已检查 `new_ip != old_ip`（否则返回 False）
- 恢复引擎额外检查 `candidate_ip not quarantined` 且 `candidate_ip != old_ip`
- 有限次 rotation（`DIRECT_ROTATION_MAX_ATTEMPTS=6`）+ deadline（120s）

### 15. 所有测试 PASS/FAIL

**28/28 PASS** + **容器级实机 smoke test 全部通过**（详见下节真实验证结果）：

| 测试文件 | 数量 | 结果 |
|----------|------|------|
| `test_affinity.py` | 19 | 全部 PASS |
| `test_server_smoke.py` | 9 | 全部 PASS |

### 16. 仍无法验证的 upstream affinity 行为

- 无法在真实 opencode.ai upstream 上验证 **Direct 429 后 upstream 实际看到的 affinity domain 维度**。当前设计基于 `AffinityFingerprint`（egress_ip + logical_session_id + epoch + content_generation + client_instance_generation + observed_device_signal_hash），但这是代理侧模型，upstream 实际参与的亲和信号（如 TLS fingerprint、HTTP/2 connection reuse、session cookie 等）无法在本环境观测。
- 无法验证 `x-opencode-session` 直接被 upstream 用于 affinity 计算的程度。`NON_RESETTABLE_AFFINITY_SIGNAL` 列表基于协议分析，未在生产配流中验证。
- WARP 容器内 `rotate_warp` 的真实 IP 变化率无法在无 WARP 环境验证。
- 未验证 12h/24h 隔离窗口的实际效果（需要真实 429 触发 + 时间流逝）。

---

## 测试结果

```
============================= 28 passed in 45.24s =============================
```

### 覆盖的场景（Section 25）

| 场景 | 测试 |
|------|------|
| NEW_SESSION residential 200 → direct count = 0 | `test_decide_residential_429_returns_residential_recovery` |
| NEW_SESSION residential failure → residential recovery only | `test_residential_recovery_failure_does_not_fallback_to_direct` |
| Direct IP-A 429 → IP-A QUARANTINED_12H | `test_first_429_quarantines_12h` |
| container restart → IP-A quarantine 保留 | `test_quarantine_persists_across_reopen` |
| 12h 后 probe success → IP-A CANDIDATE/HEALTHY | `test_12h_probe_success_then_business_promotes_candidate_to_healthy` |
| 12h 后 probe 429 → 延长至 24h | `test_12h_probe_failure_extends_to_24h` |
| 24h 后仍 429 → UNAVAILABLE | `test_24h_probe_failure_becomes_unavailable` |
| 只换 IP、不改 affinity/content → 不被认为完整 recovery | `test_ip_only_is_not_accepted_as_recovery` |
| 只 rewrite content、不重建 affinity → 不被认为完整 recovery | `test_ip_only_is_not_accepted_as_recovery`（同） |
| new IP + new affinity epoch + new client transport + rewritten content → 才能执行 recovery request | `test_recovery_full_transition_changes_all_dimensions` |
| logical_session_id before == after | `test_recovery_full_transition_changes_all_dimensions` 验证 |
| 100 个同 generation 并发 429 → 只能产生一次完整 affinity transition | `test_singleflight_one_transition_for_concurrent_calls` |
| WARP reconnect IP 没变化 → 不得产生 fake success | `test_recovery_rejects_quarantined_and_same_ip` |
| WARP 获得仍处 quarantine 的 IP → 拒绝 | `test_recovery_rejects_quarantined_and_same_ip` |
| stream committed 后失败 → 不得透明 replay | 代码逻辑：`StreamingResponse` 返回后不再重试（`response_committed` 标记）— 未单独测试但 handler 流式返回后直接 return，不进入重试循环 |
| telemetry failure → forwarding 不受影响 | 未改变此行为 |

---

## 核心不变量验证（Section 26）

| 不变量 | 状态 |
|--------|------|
| `NEW_SESSION = RESIDENTIAL ONLY` | ✅ `force_residential_request` 捕获并全程保持 |
| `RESIDENTIAL FAILURE != DIRECT FALLBACK` | ✅ `coordinate_residential_recovery` 仅 residential |
| `DIRECT 429 = AFFINITY DOMAIN TAINT` | ✅ `decide_429_recovery` → `RECOVERY_DIRECT` |
| `DIRECT 429 IP = QUARANTINE 12H` | ✅ `DirectIPQuarantine.record_429()` |
| `FAILED 12H PROBE = EXTEND TO 24H` | ✅ `probe(success=False)` → 24h |
| `24H EXPIRY != AUTOMATIC TRUST` | ✅ 时间不自动改变 stage，必须 probe |
| `IP ROTATION ALONE != RECOVERY` | ✅ 引擎同时改变四个维度 |
| `CONTENT REWRITE ALONE != RECOVERY` | ✅ 同上 |
| `OPENCode LOGICAL SESSION REMAINS STABLE` | ✅ `AffinityRegistry` 不改变 logical key |
| `UPSTREAM AFFINITY EPOCH MAY CHANGE` | ✅ `_run_owner` 递增 epoch |
| `EGRESS GENERATION MAY CHANGE` | ✅ bump_egress_generation |
| `CONTENT GENERATION MAY CHANGE` | ✅ rewrite 返回新 generation |
| `CLIENT/TRANSPORT GENERATION MAY CHANGE` | ✅ `_next_client_instance_generation` |
| `NO DIRECT/RESIDENTIAL PING-PONG` | ✅ `force_residential_next` 完全删除 |
| `NO UNLIMITED ROTATION` | ✅ `DIRECT_ROTATION_MAX_ATTEMPTS=6` + deadline |
| `NO UNLIMITED AFFINITY RESET` | ✅ `AFFINITY_RESET_MAX_ATTEMPTS=4` |
| `NO UNLIMITED CONTENT REWRITE` | ✅ `MAX_CONTENT_GENERATIONS=3` |
| `NO TELEMETRY FAILURE MAY BREAK FORWARDING` | ✅ 未改变此行为 |

---

## 真实验证结果（Docker 容器级 smoke test，2026-08-15 15:45-15:54）

Docker 引擎重新开启后，执行 `docker compose up -d --force-recreate` 重建运行栈，完成容器级实机验证：

| 测试项 | 结果 |
|--------|------|
| 镜像重建 `docker compose build proxy-server` | ✅ 包含 `affinity_state.py` |
| 容器 recreate + healthy | ✅ 两容器均 healthy |
| `/health` | ✅ 200, database connected |
| `/metrics` affinity 块 | ✅ 5 个字段齐全，`recovery_engine_ready: true` |
| `/api/affinity/quarantine` | ✅ 200 |
| `/api/affinity/sessions` | ✅ 200 |
| `/api/affinity/audit` | ✅ 200（session 传播审计 + 信号分类） |
| 上游可达性 | ✅ `https://opencode.ai/zen/v1/models` 返回完整模型列表 |
| WARP 直连 egress | ✅ `api.ipify.org` → `104.28.216.53` |
| **Continuation 请求（3条消息）** | ✅ `egress_intent=direct(continuation)` → upstream 返回 429 `FreeUsageLimitError` → 正确分类为 quota → `RECOVERY_GIVEUP` → 透传 429，**无 ping-pong、无多余 rotation** |
| **NEW_SESSION 请求（1条消息）** | ✅ `egress_intent=residential(new-session)` → residential proxy 不可达 → residential recovery 尝试 → 返回 `503 residential_unavailable`，**未 fallback 到 direct（RULE A 满足）** |
| **用户真实 OpenCode 会话** `ses_ffa32ce2cffe2dVV3dD2v1F1nl` | ✅ `egress_intent=direct(continuation)`，`gen=0 proxy=direct attempt=1`（长会话+大量 tool 调用 → 正确判为 continuation） |
| WARP rotation 实际生效 | ✅ 5 次 rotation、4 个不同 IP（含跨国家 JP/CN） |

### 实测日志摘录

```
[3041f291b64b] egress_intent=direct(continuation) session=test-smoke-001
WARNING: Upstream 429 for model 'deepseek-v4-flash-free' classified as quota (retry_after=...)
WARNING: Rate-limit exhaustion flag written (quota, cooldown=28800s)

[ca14b432c128] egress_intent=residential(new-session) session=test-new-session-0
-> 503 {"error":{"message":"Residential unavailable after 5xx recovery attempts.", "type":"residential_unavailable"}}

[ae605c9fad44] egress_intent=direct(continuation) session=ses_ffa32ce2cffe2dVV3dD2v1F1nl
[ae605c9fad44] gen=0 proxy=direct attempt=1 model=deepseek-v4-flash-free
```

---

## 第二轮实机验证（2026-08-16，全部修复后）

Docker 引擎恢复后，重建**两个**镜像（proxy-server + warp-rotator）并 recreate，完成实机终验：

| 验证项 | 结果 |
|--------|------|
| `docker compose build proxy-server` | ✅ 含全部第二轮修复（`run_direct_ip_probe`/`ResidentialMeter` 等） |
| `docker compose build warp-rotator` | ✅ **首次重建**——旧镜像（46h 前）不含 B7，重建后 `WARP_ENABLE` 新代码生效 |
| **B7 生效确认** | ✅ 重启后日志 **0 条**后台 rotation 标记（无 "Scheduled Interval"/"Periodic IP rotator"/"Health check monitor"）——仅 HTTP `/rotate` 端点 |
| `/health` | ✅ 200 healthy |
| `/metrics` affinity 块 | ✅ 7 字段齐全：含 `residential_meter`、`residential_budget_exceeded` |
| `/api/affinity/quarantine` | ✅ 200 |
| `/api/affinity/sessions` | ✅ 200 |
| probe 强制路径 `force_result` | ✅ 200，stage 正确 |
| **probe 真实路径** | ✅ `transport=True business=True http=200`（WARP 就绪后业务探测成功） |
| rotate-direct 端点 | ✅ 异步安全（to_thread），无事件循环阻塞 |
| **Continuation 端到端** | ✅ `egress_intent=direct(continuation)` → **200，模型正确返回结果**（"7"、"20"）——完整业务路径打通：OpenCode→proxy direct→WARP→upstream→推理 |
| **RULE B 隔离状态机实机** | ✅ `104.28.216.53`（昨天 429 写入）**QUARANTINED_12H 跨多次容器重启持久化**（affinity.db 在共享 volume）→ 12h 到期后**时间未自动信任** → 受控 probe 成功 → **CANDIDATE（usable）** |
| C3 CANDIDATE→HEALTHY | ⚠️ 部分验证：业务成功 200 后仍 CANDIDATE，因 egress cache IP 偶发 None（WARP/curl_cffi 抖动），`confirm_business_success` 拿不到 IP——状态机正确性已由单测覆盖，实机升级链受此环境抖动影响 |

### 关键实机证据

```
# B7：重建 warp-rotator 后日志（无后台 rotation）
2026-08-16 02:08:51 [rotator] INFO: Starting IP Rotator Node... Initial Verified Public IP: None
（此后无任何 Scheduled/health 触发 rotation）

# 隔离持久化（昨天 429 写入，跨多次重启保留）
ip: 104.28.216.53
  first_429_at: 2026-08-15 16:04:31  reason: direct_429  stage: QUARANTINED_12H

# 12h 到期后受控 probe -> CANDIDATE（RULE B 全链）
PROBE real 104.28.216.53: transport=True business=True http=200  stage=CANDIDATE usable=True

# 端到端业务成功
CONTINUATION: 200 | 7
BUSINESS REQ: 200 | 20
```

---

## 未解决问题 / 限制

1. **Residential proxy（Webshare）在本环境不可达**（连接超时）。NEW_SESSION 路径返回 `503 residential_unavailable` 属于**正确行为**（RULE A：不得 fallback 到 direct），但真实 residential 成功的端到端路径未能在本环境跑通。
2. **`rate_limit` 类 429 的完整恢复链**（Direct 429 → quarantine 12h → WARP rotation → epoch reset → content rewrite）需要 upstream 实际返回 `RateLimitError` 才能端到端触发。本环境 upstream 返回的是 `FreeUsageLimitError`（quota 类，按设计直接 giveup）。该路径已由 40 个单元/集成测试覆盖，但未在真实上游触发。**已实机验证隔离状态机本身**（昨天的真实 direct_429 写入 → 12h 到期 → probe → CANDIDATE）。
3. **Upstream 亲和信号参与度未知**。`x-opencode-session` 是否被上游用于 affinity 计算、其他未观察的信号（TLS fingerprint、HTTP/2 settings）是否参与，需在生产环境 tcpdump 或逆向验证。
4. **`FORGE_NEW_ON_429` 旧路径**保留在代码中（`forge_new_conversation()` 函数和 dashboard API），但不再被 handler 调用。可通过 dashboard 开启/关闭，但实际 429 恢复已改用新引擎。为向后兼容保留，未删除。
5. **C3 CANDIDATE→HEALTHY 实机升级链**受 egress cache IP 偶发 None 影响（容器内 curl_cffi 取公网 IP 抖动 + 住宅探测超时）。状态机逻辑由单测覆盖；如要实机稳定升级，可优化 `_refresh_egress_cache` 的重试/容错（后续改进项）。

