# 运维手册（OPERATIONS）

---

## 1. 容器与镜像

| 容器 | 镜像 | 端口 | 角色 |
|------|------|------|------|
| `opencode_proxy_server` | `rotator-project-proxy-server` | 8000（共享 warp ns） | 代理 + 引擎 |
| `opencode_warp_rotator` | `rotator-project-warp-rotator` | 8001 | WARP 旋转 /rotate |

> **重要**：`network_mode: "service:warp-rotator"`——proxy 与 warp 共享网络命名空间，proxy 的 direct 出口就是 WARP 出口。

### 重建与重启
```bash
# 改了代码后：两个镜像都要 build（warp-rotator 常被漏掉！）
docker compose build proxy-server warp-rotator
docker compose up -d --force-recreate
```

> **⚠️ 陷阱（2026-08-18 实测）**：`network_mode: service:warp-rotator` 的绑定在 warp-rotator **单独重建后失效**——proxy-server 的 SandboxKey 变空、完全断网（无默认路由，只剩回环），宿主机 8000 端口映射失效、xray 探测全失败。
> - **症状**：宿主机 `curl 127.0.0.1:8000` 秒拒（HTTP 000）；proxy-server 容器内只能访问自己，`google/opencode.ai` 全 000。
> - **检查**：`docker inspect opencode_proxy_server --format "{{.NetworkSettings.SandboxKey}}"`（空 = 已失效）。
> - **修复**：用 `docker compose up -d --force-recreate proxy-server`（或同时重建两个），**不要单独 `docker restart` / recreate warp-rotator**。
> - **单独重建 proxy-server 是安全的**（重新 attach 当前 warp-rotator 的 ns，warp-rotator 不会被牵连）。

### airport_sync 启动时序
- 容器启动早期 WARP DNS 可能未就绪，airport_sync 首次拉订阅会失败（`curl sub failed rc=6`）。
- v3.1.3 起：失败后 **60s 自动重试**（此前直接等 6h 导致 xray 起不来），且拉订阅带 DoH/override DNS 兜底（`--resolve`）。
- 排查：`docker logs opencode_warp_rotator 2>&1 | Select-String "airport-sync"`。

### 健康检查
```bash
curl http://127.0.0.1:8000/health
docker ps --format "{{.Names}} {{.Status}}"
```

---

## 2. 环境变量全表

### proxy-server
| 变量 | 默认 | 说明 |
|------|------|------|
| `OPENCODE_ZEN_PORT` | 8000 | 监听端口 |
| `OPENCODE_ZEN_TARGET_BASE` | `https://opencode.ai/zen/v1` | upstream |
| `RESIDENTIAL_FOR_NEW_CONVERSATION` | true | 新会话走住宅 |
| `RESIDENTIAL_FOR_SUBAGENT` | true | 子代理首请求走住宅 |
| `RESIDENTIAL_PROXY_URL` | webshare 默认 | 住宅代理凭据（生产放 .env） |
| `AFFINITY_REWRITE_STRATEGY` | `compress_context` | 内容重写策略 |
| `DIRECT_ROTATION_MAX_ATTEMPTS` | 6 | 恢复旋转上限 |
| `DIRECT_ROTATION_TOTAL_DEADLINE_MS` | 120000 | 旋转期限 |
| `DIRECT_ROTATION_BACKOFF_MS` | 2000 | 旋转退避 |
| `AFFINITY_RESET_MAX_ATTEMPTS` | 4 | 会话亲和重置上限 |
| `MAX_CONTENT_GENERATIONS` | 3 | 会话内容代数上限 |
| `TOTAL_RECOVERY_DEADLINE_MS` | 180000 | 恢复总期限 |
| `QUARANTINE_12H_SECONDS` | 43200 | 12h 窗口（可调，测试用） |
| `QUARANTINE_24H_SECONDS` | 86400 | 24h 窗口 |
| `RESIDENTIAL_MAX_ATTEMPTS` | 4 | 住宅恢复尝试上限 |
| `RESIDENTIAL_DEADLINE_MS` | 60000 | 住宅恢复期限 |
| `RESIDENTIAL_HARD_BUDGET_REQUESTS` | 5000 | 住宅请求硬预算 |
| `RESIDENTIAL_HARD_BUDGET_USD` | 10.0 | 住宅成本硬预算 |
| `METRICS_DB_PATH` | `/app/data/metrics.db` | 指标库 |
| `AFFINITY_DB_PATH` | `dirname(METRICS_DB_PATH)/affinity.db` | 隔离 + ledger 库 |
| `WARP_ROTATOR_URL` | `http://127.0.0.1:8001` | rotator 服务 |

### warp-rotator
| 变量 | 默认 | 说明 |
|------|------|------|
| `WARP_ENABLE_PERIODIC_ROTATION` | false | **B7**：定时轮换（默认关） |
| `WARP_ENABLE_HEALTH_ROTATION` | false | **B7**：健康检查触发轮换（默认关） |
| `WARP_CHECK_ENDPOINT` | `https://opencode.ai` | 健康检查端点 |
| `WARP_ROTATION_INTERVAL` | 300 | 仅当 periodic 开启时生效 |

---

## 3. 控制端点

| 端点 | 方法 | 说明 |
|------|------|------|
| `/health` | GET | 健康 |
| `/metrics` | GET | 全量状态（含 `affinity` 块：quarantine/ledger/meter） |
| `/v1/models` | GET | 模型列表 |
| `/v1/chat/completions` `/v1/messages` `/v1/responses` | POST | 三套推理 API |
| `/api/affinity/quarantine` | GET | 隔离 IP 列表 |
| `/api/affinity/sessions` | GET | 会话 ledger |
| `/api/affinity/probe` | POST | `{"ip":..., "force_result":bool?}` 真实/强制 probe |
| `/api/affinity/rotate-direct` | POST | 手动 WARP 旋转（走恢复引擎锁） |
| `/api/affinity/audit` | POST | `{"headers":..., "egress_ip":...}` 信号审计 |
| `/api/conversations` | GET | 会话统计 |
| `/api/rate-limit/status` | GET | 429 冷却状态 |

---

## 4. 故障排查

### 4.1 上游 429
- 日志：`Upstream 429 for model ... classified as <quota|rate_limit|upstream_rate_limit>`
- quota → giveup（账户/套餐限制，IP 旋转无用），写 `rate_limit_flag.json`（8h）
- rate_limit → 进入亲和恢复
- 查询：`/api/affinity/quarantine`、`/api/rate-limit/status`

### 4.2 NEW_SESSION 返回 503 residential_unavailable
- 住宅代理不可达（检查网络），**这是正确行为**（RULE A：不 fallback direct）
- 排查：`docker logs opencode_proxy_server | grep residential`；`_rotate_residential_ip` probe 失败
- 检查预算：`/metrics` → `affinity.residential_budget_exceeded`

### 4.3 WARP IP 不变
- `/api/affinity/rotate-direct` 返回 `rotation-rejected` → WARP 没换 IP（Cloudflare 分配复用）
- 等待后重试；多次同 IP 是 WARP 行为，非 bug（same-IP 拒绝是设计）

### 4.4 事件循环/性能
- 若 `/health` 变慢：查是否有大量并发的恢复请求（async singleflight 应已避免 waiter 占线程）
- 确认单 worker：`uvicorn` 默认 `--workers 1`

### 4.5 隔离数据异常
- `affinity.db` 在共享 volume `/app/data`；误删会丢隔离+ledger
- 手动清除某 IP：直接删该行（或用 probe force_result 改变状态）

---

## 5. 日志速读

```bash
# 实时
docker logs -f opencode_proxy_server

# egress intent（路由是否正确）
docker logs opencode_proxy_server | grep egress_intent
#  → residential(new-session) 或 direct(continuation)

# 恢复事件
docker logs opencode_proxy_server | grep -i "affinity recovery\|rebase\|quarantine"

# rotator 无后台 rotation（B7 生效确认）
docker logs opencode_warp_rotator | grep -i "Scheduled\|Periodic\|Health check"   # 应无输出
```

---

## 6. 数据持久化位置

| 数据 | 文件 | 容器路径 |
|------|------|----------|
| 指标 | `data/metrics.db` | `/app/data/metrics.db` |
| 隔离 + 会话 ledger | `data/affinity.db` | `/app/data/affinity.db` |
| 代理列表 | `data/proxies.txt` | `/app/data/proxies.txt` |
| 429 flag | `data/rate_limit_flag.json` | `/app/data/rate_limit_flag.json` |

共享 volume `./data:/app/data`——**容器重启/重建不丢数据**（这是隔离持久化的关键）。

---

## 7. 生产部署检查单

- [ ] `RESIDENTIAL_PROXY_URL` 移到 `.env`（不留在 compose 明文）
- [ ] `workers=1` 确认（多 worker 需迁移 singleflight 到 SQLite lease）
- [ ] 住宅预算按实际套餐设置（`RESIDENTIAL_HARD_BUDGET_*`）
- [ ] WARP 账号可用（`warp-cli registration new` 能成功）
- [ ] 监控 `/metrics` affinity 块（quarantined_ip_count / budget）
- [ ] 日志接入采集（JSON 格式 `LOG_FORMAT=json`）
