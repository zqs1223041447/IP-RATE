# OpenCode IP Rotator（Zen 代理）

一个 FastAPI 代理服务，将 OpenCode 客户端的请求转发到 `opencode.ai/zen/v1`，支持 **住宅代理**（NEW_SESSION 首请求）、**机场多节点池**（continuation 主力出口，xray 承载）与 **WARP**（兜底），并在上游 429 时执行**机场节点轮换 / 亲和域污染隔离与恢复**（Affinity Domain Taint → Quarantine → Affinity Epoch Reset）。

> 版本：v3.1.2（机场池版：订阅同步 + xray 多节点 SOCKS5 池 + 热重载 + quota 429 换节点；仪表盘重构）
> 状态：**51/51 引擎测试通过，机场池端到端实机验证通过（REQ1 住宅 200 / REQ2 机场池 200）**

---

## 1. 快速开始

### 环境要求
- Docker + Docker Compose
- Cloudflare WARP（warp-rotator 容器内）
- 住宅代理（Webshare rotating SOCKS5，可换）

### 启动
```bash
docker compose build proxy-server warp-rotator
docker compose up -d --force-recreate
```

### 验证
```bash
# 健康检查
curl http://127.0.0.1:8000/health

# 亲和/隔离状态
curl http://127.0.0.1:8000/api/affinity/quarantine
curl http://127.0.0.1:8000/api/affinity/sessions
curl http://127.0.0.1:8000/api/affinity/audit

# 本地测试
python -m pytest test_affinity.py test_server_smoke.py -q
```

---

## 2. 业务规则（不可违反）

| 规则 | 内容 |
|------|------|
| **RULE A** | NEW_SESSION 必须只走住宅代理；住宅失败只能住宅恢复，**严禁 fallback 到 direct**。生产 guard：`_assert_egress_policy()` |
| **RULE B** | Direct IP 429 → `QUARANTINED_12H`（首次 429 起 12h）→ 仅受控 probe → 失败延 `QUARANTINED_24H`（`first_429_at + 24h` 绝对时间）→ 仍失败 `UNAVAILABLE`。**时间到期绝不自动信任**，必须 probe 成功 → `CANDIDATE` → 真实业务成功 → `HEALTHY` |
| **亲和域污染** | Direct 429 = upstream affinity domain 被污染（非内容被标记）。恢复 = **亲和纪元重置**（五维全变）：新 IP + 新 egress_generation + 新 affinity_epoch + 新 client_instance_generation + 重写内容 outbound 表示，同时 **OpenCode 逻辑会话 ID 保持不变** |
| **无 ping-pong** | 已彻底删除 residential↔direct 互跳 |
| **有上限** | `MAX_CONTENT_GENERATIONS`(3) / `AFFINITY_RESET_MAX_ATTEMPTS`(4) / `TOTAL_RECOVERY_DEADLINE_MS`(180s) / `DIRECT_ROTATION_MAX_ATTEMPTS`(6)，超限返回失败，绝不无限恢复 |

---

## 3. 功能特性

- **三套 API**：OpenAI `/v1/chat/completions`、Anthropic `/v1/messages`、Responses `/v1/responses`
- **机场多节点池**：订阅拉取 + SS 解码 + 每节点一个 xray 本地 SOCKS5 入口（10880+），`proxies.txt` 自动热重载，轮换出口 IP 规避上游每 IP 配额
- **三出口智能路由**：新会话/子代理首请求 → 住宅；续接请求 → 机场池轮换；机场池空 → WARP 兜底
- **quota 429 换节点**：机场节点被限流（`FreeUsageLimitError`）自动推进到下一节点（新 IP=新配额），池内轮换完毕才 giveup
- **429 分级**：quota（机场池换节点 / 池尽 giveup）/ rate_limit（恢复）/ upstream_rate_limit（恢复）
- **Direct IP 隔离状态机**：12h → 24h → UNAVAILABLE，SQLite + WAL 持久化，跨容器重启保留
- **亲和纪元重置**：EgressSnapshot 固化 + 全局 generation 收口（singleflight key = observed_generation）+ 五维恢复
- **住宅恢复**：仅住宅，单flight，预算门禁（`ResidentialMeter` + `try_reserve/settle` 原子预占）
- **流式安全**：commit 前预拉首块，空流可重试，commit 后绝不透明重放
- **内容重写**：语义保持压缩，仅删 assistant/tool 合成错误物，不误删 user 讨论
- **会话 ledger 持久化**：恢复预算 / epoch / taint 跨重启保留
- **可观测性**：`/metrics` affinity 块、dashboard 双面板、`/api/affinity/*` 控制端点

---

## 4. 目录结构

```
rotator-project/
├── AGENTS.md               # AI 代理工作流规则 + 文档索引（开工前必读）
├── server.py               # FastAPI 代理服务 + 引擎集成（~3100 行）
├── affinity_state.py       # 核心引擎：隔离状态机 / 注册表 / 恢复引擎 / 计费（stdlib-only）
├── rotator.py              # WARP 旋转器（仅 /rotate 端点由引擎调用）
├── airport_sync.py         # 机场订阅同步器：拉取+解码 SS 节点 + xray 配置 + proxies.txt 热更新
├── rate_limits.py          # 429 分类器
├── Dockerfile.proxy        # proxy 镜像（打包 affinity_state.py）
├── Dockerfile.warp         # WARP rotator 镜像（含 xray + airport_sync）
├── docker-compose.yml      # 双容器编排
├── templates/dashboard.html    # 仪表盘（含 Direct 亲和 + 会话亲和面板）
├── test_affinity.py        # 引擎单元测试
├── test_server_smoke.py    # 服务集成测试
├── test_airport_pool.py    # 机场池出口选择单元测试
├── vendor/xray/            # xray-core 二进制（镜像构建时 COPY）
├── data/                   # 共享数据卷（metrics.db / affinity.db / proxies.txt / gtm_overrides.json）
├── versions/               # 源码版本快照（v3.1 / v3.1.1 / ...）
├── OpenCode-IP-Rotator/    # 分发副本（与根目录保持一致）
├── release/                # 发布包（opencode-ip-rotator/ + zip）
└── docs/                   # 模块地图/状态/进展/版本/架构/测试/运维/报告
```

---

## 5. 核心架构速览

```
OpenCode ──► proxy-server (FastAPI)
                │
                ├─ NEW_SESSION ──► 住宅代理 (Webshare rotating)
                │                     └─ 失败 ──► 住宅恢复（绝不 direct）
                │
                └─ continuation ──► 机场节点池 (xray SOCKS5 10880+i, 轮换)
                                      └─ 空池 ──► WARP (兜底)
                                      └─ quota 429 ──► 推进下一机场节点（新 IP=新配额）
                                      └─ Direct 429 ──► DirectIPQuarantine(12h→24h→UNAVAILABLE)
                                                          └─ Affinity Epoch Reset（EgressSnapshot + 全局 generation 收口）
                                                              新 IP + 新 gen + 新 epoch + 新 client + 重写内容
                                                              保持 logical_session_id 不变
```

关键概念（详见 `docs/ARCHITECTURE.md`）：
- **EgressSnapshot**：请求发出时固化的不可变出口快照，响应处理基于它（消除 TOCTOU）
- **全局 EgressTransitionCoordinator**：singleflight key = observed_generation，一个旧 gen 最多一次有效全局 transition，其余 rebase
- **ensure_ready()**：每个 direct outbound 前强制消费 taint 状态

---

## 6. 运维速查

| 操作 | 命令 |
|------|------|
| 重建镜像（改代码后必做） | `docker compose build proxy-server warp-rotator` |
| 重启 | `docker compose up -d --force-recreate` |
| 看日志 | `docker logs -f opencode_proxy_server` |
| 手动换 WARP IP | `POST /api/affinity/rotate-direct`（走恢复引擎同一把锁） |
| 手动 probe | `POST /api/affinity/probe {"ip":"...","force_result":true}` |
| 清预算门禁 | `POST /api/affinity/audit`（查看）；预算环境变量调大 |

关键环境变量（完整列表见 `docs/OPERATIONS.md`）：

| 变量 | 默认 | 说明 |
|------|------|------|
| `AIRPORT_SUB_URL` | 订阅链接（sub=2, 34 个 ss 节点） | 机场订阅地址，`airport_sync.py` 拉取 |
| `AIRPORT_MAX_NODES` | `20` | 机场池最大节点数（xray inbounds 数） |
| `AIRPORT_BASE_PORT` | `10880` | 机场池本地 SOCKS5 起始端口 |
| `AIRPORT_REFRESH_INTERVAL` | `21600` | 订阅刷新间隔（秒，默认 6h） |
| `GTM_OVERRIDES_FILE` | `/app/data/gtm_overrides.json` | GTM 域名→真实 IP 覆盖表（宿主机解析注入） |
| `AFFINITY_REWRITE_STRATEGY` | `compress_context` | 内容重写策略 |
| `RESIDENTIAL_PROXY_URL` | （compose 有默认 webshare） | 住宅代理凭据 |
| `DIRECT_ROTATION_MAX_ATTEMPTS` | `6` | 单次恢复最大旋转次数 |
| `TOTAL_RECOVERY_DEADLINE_MS` | `180000` | 恢复总期限 |
| `WARP_ENABLE_PERIODIC_ROTATION` | `false` | B7：后台定时轮换（默认关） |
| `WARP_ENABLE_HEALTH_ROTATION` | `false` | B7：健康检查触发轮换（默认关） |

---

## 7. 已知限制

1. `rate_limit` 类 429 完整恢复链未在真实上游触发（本环境上游返回 quota 类，按设计池内换节点）——已由 51 测试覆盖
2. 住宅代理可达性受网络影响（环境时通时不通）
3. 仅支持单 worker（`workers=1`）；线程级 singleflight 未做分布式协调
4. 机场 GTM 按 DNS 源 IP 分配节点：WARP 源拿到黑洞 IP（127.127.127.5），需宿主机（住宅源）解析真实 IP 注入 `data/gtm_overrides.json`（见 `docs/OPERATIONS.md`）
5. `FORGE_NEW_ON_429` 旧路径保留未删（已不参与 429 恢复）

---

## 8. 文档导航

| 文档 | 内容 |
|------|------|
| `docs/STATUS.md` | 当前状态 + 下一步计划（每次开工前必读） |
| `docs/PROGRESS.md` | 工作进展时间线 |
| `docs/MODULES.md` | 代码模块地图（改代码前必读） |
| `docs/VERSIONS.md` | 版本历史 + 源码快照机制 |
| `docs/HANDOFF.md` | 完整交接（文件改动、测试、实机验证、遗留问题） |
| `docs/ARCHITECTURE.md` | 核心架构与状态机详解 |
| `docs/TESTING.md` | 测试矩阵与运行方法 |
| `docs/OPERATIONS.md` | 运维手册（env / 命令 / 故障排查） |
| `docs/DEPLOY_ON_NEW_MACHINE.md` | 新机器部署步骤 |
| `docs/FINAL_REPORT.md` | 三轮整改完整报告 + 27 节 16 问回答 |
