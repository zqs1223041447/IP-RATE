# 项目交接文档（HANDOFF）

**交接日期**：2026-08-16
**交接状态**：三轮整改全部完成，**51/51 测试通过**，Docker 实机验证通过。
**交接对象**：下一个执行 AI / 维护者。

---

## 1. 项目是什么

FastAPI 代理服务：把 OpenCode 客户端请求转发到 `opencode.ai/zen/v1`（OpenAI/Anthropic/Responses 三套 API）。双出口：住宅代理（NEW_SESSION）+ Direct/WARP（continuation）。核心价值：**Direct 429 的亲和域污染隔离与恢复**。

---

## 2. 三轮工作回顾

| 轮次 | 内容 | 驱动 |
|------|------|------|
| 第一轮 | 核心重构：隔离状态机、亲和纪元重置、去 ping-pong、Singleflight、内容重写 | 原始需求 Prompt |
| 第二轮 | 严格复查修复：A1 事件循环阻塞、A2 等待超时、B4 上限执行、B5 传播、B6 真实 probe、B7 停后台 rotation、B8 inflight、B9 计费、B10 流式预检、B11 dashboard | 自查清单（27 节逐项） |
| 第三轮 | GPT 审查修复：P0-1 全局 generation 收口、P0-2 EgressSnapshot、P0-3 ensure_ready、P1-4 async waiter、P1-5 ledger 持久化、RULE A guard、RULE B 绝对时间/CAS、内容重写 provenance、meter reserve/settle | chatgpt.com 架构审查 |

---

## 3. 文件改动最终状态

| 文件 | 状态 | 作用 |
|------|------|------|
| `affinity_state.py` | 新增 | 核心引擎（stdlib-only）：隔离状态机 / 会话 ledger / 恢复引擎 / 计费 / 内容重写 / 信号审计 |
| `server.py` | 大改 | FastAPI 服务 + 引擎集成（snapshot/ensure_ready/guard/async singleflight） |
| `rotator.py` | 小改 | WARP 旋转（B7：默认停后台循环，仅 /rotate） |
| `rate_limits.py` | 未改 | 429 分类器 |
| `test_affinity.py` | 新增 | 引擎单测（含 GPT 新增 generation race / stale / same-IP / ledger） |
| `test_server_smoke.py` | 新增 | 服务集成测试（含 RULE A guard / 429 classifier） |
| `Dockerfile.proxy` | 改 | `COPY affinity_state.py` |
| `docker-compose.yml` | 改 | env 清理（AFFINITY_REWRITE_STRATEGY / RESIDENTIAL_PROXY_URL） |
| `templates/dashboard.html` | 改 | 新增「Direct 亲和状态」「会话亲和」面板 |
| `docs/*` | 新增 | 本文档 + 架构/测试/运维/部署/报告 |

---

## 4. 核心不变量（测试可断言）

| 不变量 | 实现 |
|--------|------|
| NEW_SESSION = 住宅 only | `should_force_residential` + `_assert_egress_policy` guard |
| 住宅失败 ≠ direct fallback | `coordinate_residential_recovery` 仅住宅 |
| Direct 429 = 亲和域污染 | `decide_429_recovery` → direct 恢复 |
| 429 IP → 12h 隔离 → 24h → UNAVAILABLE | `DirectIPQuarantine`（绝对时间 + CAS） |
| 时间到期 ≠ 自动信任 | 仅 probe 成功推进状态 |
| IP 旋转 ≠ 恢复 | 五维提交（IP/gen/epoch/client/content） |
| logical_session 稳定 | `AffinityRegistry` key 不变 |
| 一个 egress_gen 最多一次全局 transition | `coordinate` singleflight key = observed_generation |
| 响应归属基于 snapshot | `EgressSnapshot` 固化 |
| tainted 被数据面消费 | `ensure_ready()` 出站前调用 |
| 无无限恢复 | 预算上限（ledger 持久化） |

---

## 5. 验证记录

### 5.1 测试（51/51 PASS）
- `test_affinity.py`：隔离状态机、恢复引擎、住宅/计费、重写/审计 + GPT 新增 4 组
- `test_server_smoke.py`：端点、decide 三分支、wired 引擎、RULE A guard、429 classifier ×5

### 5.2 实机验证（Docker，三台镜像重建）
| 轮次 | 关键证据 |
|------|----------|
| 1 | 端点 200；continuation→quota giveup；NEW_SESSION→503 residential_unavailable（住宅不可达，无 fallback） |
| 2 | B7 生效（0 后台 rotation）；continuation 200（"7"/"20"）；RULE B 全链：QUARANTINED_12H→12h→probe→CANDIDATE 持久化 |
| 3 | ROTATE-DIRECT 走 coordinator（rotation-rejected）；CANDIDATE 跨重启；NEW_SESSION 住宅真实成功 200（webshare 可达） |

---

## 6. 已知限制 / 遗留

1. **`rate_limit` 类 429 完整恢复链未在真实上游触发**——本环境上游返回 quota 类（按设计 giveup）。已由 51 测试覆盖，未实机跑通 Direct 429→rotate→epoch reset 全链。**接手后若遇真实 `RateLimitError`，优先观察此路径**
2. 住宅代理可达性随网络波动（环境问题，非代码）
3. **仅支持单 worker**（`workers=1`）。多 worker 需把线程级 singleflight/内存 Future 迁移到 SQLite lease 或独立 coordinator
4. `FORGE_NEW_ON_429` 旧路径保留未删（`forge_new_conversation()` + dashboard API），已不参与 429 恢复，可择机清理
5. egress cache IP 偶发 None（容器内 `get_public_ip()` 抖动）——已通过 snapshot 消除其 correctness 影响，仅影响 dashboard 显示

---

## 7. 接手后建议顺序

1. `python -m pytest test_affinity.py test_server_smoke.py -q` 确认环境一致
2. 按 `docs/DEPLOY_ON_NEW_MACHINE.md` 部署（若换机器）
3. 配置住宅代理 `.env` + 检查 WARP
4. 实机观察：continuation 200、NEW_SESSION 住宅路径、/metrics affinity 块
5. 若遇真实 rate_limit 429，验证完整恢复链并回报
6. 可选清理：`FORGE_NEW_ON_429` 旧路径、多 worker 协调
