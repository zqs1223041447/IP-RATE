# MODULES.md — 代码模块地图

> 本文档是**修改代码前的必读指引**：每个文件的职责、关键符号、依赖方向、修改影响面、测试方法。
> 改任何代码前，先读本节；改完后跑 `docs/TESTING.md` 对应测试。

---

## 0. 依赖方向总览

```
rotator.py (WARP 旋转器) ←─┐
affinity_state.py (核心引擎, stdlib-only) ←─┐
rate_limits.py (429 分类) ←─┐
                             ├── server.py (FastAPI 代理, 唯一入口, ~3100 行)
airport_sync.py (机场池同步, 独立进程) ──► proxies.txt ──► server.py 热重载
manager.py (容器重建工具, 独立)     ←── rotator.py 调用
```

- `server.py` 是唯一对外服务（8000），其余模块只被它 import（或独立进程经文件通信）。
- `affinity_state.py` 刻意保持 stdlib-only，可独立测试。
- `airport_sync.py` 在 warp-rotator 容器内独立运行，与 server 通过 `proxies.txt` 文件热重载通信。

---

## 1. server.py — FastAPI 代理服务（唯一入口，约 3100 行）

### 职责
把 OpenCode 客户端请求转发到 `opencode.ai/zen/v1`（chat/messages/responses 三套 API），
实现三出口智能路由（住宅 / 机场池 / WARP）、429 分级恢复、会话亲和、流式转发、可观测性 API。

### 关键符号（行号随版本漂移，按名检索）
| 区域 | 关键函数 | 说明 |
|------|----------|------|
| 出口路由 | `get_next_outbound_proxy()` `_pick_airport_proxy()` `force_advance_outbound_proxy()` | NEW_SESSION→住宅；continuation→机场池轮换；空池→WARP。`_pick_airport_proxy` 是机场池轮换核心 |
| 429 恢复 | `decide_429_recovery()` `maybe_retry_on_429()` | quota→`RECOVERY_ADVANCE` 换机场节点；rate_limit→恢复；upstream_rate_limit→恢复 |
| 规则 guard | `_assert_egress_policy()` | RULE A 生产守卫：住宅请求严禁 fallback direct |
| 代理池 | `load_proxy_list()` `_proxy_reload_loop()` `_probe_loop()` | 读 proxies.txt + PROXY_LIST 环境变量；5s mtime 热重载；定期探测节点健康 |
| 亲和引擎桥 | `capture_egress_snapshot()` `run_direct_recovery_async()` `_confirm_direct_ip_success()` | 调用 affinity_state 的恢复引擎 |
| 会话管理 | `create_fresh_session()` `bump_egress_generation()` `rotate_egress_now()` | 全局 generation + session 回收 |
| API 端点 | `/api/egress` `/api/egress/advance` `/api/egress/select` `/api/egress/static` `/api/proxy/probe` `/api/affinity/*` `/metrics` `/health` `/v1/*` | 见 README §6 与 §8 |
| 数据层 | `init_db()` `log_rate_limit_event()` `load_metrics_from_db()` | SQLite（data/metrics.db） |

### 修改守则
- **改路由策略前**：必须读 `docs/ARCHITECTURE.md`（EgressSnapshot、generation 收口、singleflight）——这类改动极易破坏 RULE A/B。
- 新增端点：仿照现有 `@app.get/post` 模式，注意锁（`_egress_mode_lock`、`_proxy_rotation_lock`）与异步包装。
- 日志用 `JSONFormatter`；`redact_for_log()` 屏蔽凭据，勿在日志里打印完整代理 URL。
- 测试：`test_server_smoke.py`（TestClient 冒烟）+ 实机验证（README §1）。

### 影响面
所有功能都在此收口；改错一处可能影响全部三条请求路径。改动后必须跑三个测试文件 + 实机 REQ1/REQ2。

---

## 2. affinity_state.py — 核心引擎（约 1600 行，stdlib-only）

### 职责
Direct IP 隔离状态机（12h→24h→UNAVAILABLE）、亲和域信号分类、恢复引擎
（DirectAffinityRecovery / 纪元重置）、内容重写、住宅恢复预算门禁。**无网络、无 FastAPI 依赖。**

### 关键符号
| 类/函数 | 说明 |
|---------|------|
| `DirectIPQuarantine` | 隔离状态机：`QUARANTINED_12H → QUARANTINED_24H → UNAVAILABLE`，SQLite + WAL 持久化 |
| `AffinityRegistry` | 亲和域注册表 + 纪元（epoch）管理 + 恢复预算持久化 |
| `DirectAffinityRecovery` | 主恢复引擎：五维纪元重置（新 IP + 新 gen + 新 epoch + 新 client gen + 重写内容），保持 logical_session_id 不变 |
| `EgressSnapshot` | 请求发出时固化的不可变出口快照（TOCTOU 消除） |
| `ResidentialMeter` | 住宅恢复预算门禁：`try_reserve/settle` 原子预占 |
| `classify_affinity_signals()` | 从 header 提取亲和信号（五维） |
| `rewrite_conversation_for_affinity_recovery()` | 语义保持压缩，仅删 assistant/tool 合成错误物 |
| `coordinate_residential_recovery()` | 住宅恢复协调（单flight） |

### 修改守则
- **RULE B 是不可违反项**：时间到期绝不自动信任，必须 probe 成功→CANDIDATE→真实业务成功→HEALTHY。
- 保持 stdlib-only（新增依赖需在 README/requirements 声明并说明理由）。
- 新状态必须同步更新 `AffinityStateEnum` / `ContentStateEnum` 与持久化格式（跨版本兼容）。
- 测试：`test_affinity.py`（51 个测试，纯引擎，无需容器）。

### 影响面
被 server.py 深度依赖；改动状态机/恢复逻辑时，先跑 `test_affinity.py` 全绿再谈集成。

---

## 3. airport_sync.py — 机场订阅同步器（独立进程）

### 职责
在 warp-rotator 容器内后台运行：拉取 SS 订阅 → 解码节点 → 生成 xray 多节点配置 →
启动/重启 xray → 并行探测节点 → 把可用节点写成 `proxies.txt`（增量写：首个可用节点先上线）。

### 关键符号
| 函数 | 说明 |
|------|------|
| `fetch_subscription()` / `decode_subscription()` | 拉取/解码订阅（34 个 ss:// 节点） |
| `resolve_host()` | 解析节点域名 → 可连通 IP（GTM override 表 + DoH + TCP 探测，绕 WARP DNS 投毒） |
| `build_xray_config()` | 并行生成 xray 配置（20 个本地 SOCKS5 入口 10880+i + 对应 outbound） |
| `probe_nodes()` | 并行探测（12 workers），`len(good)==1` 即增量写 proxies.txt |
| `write_proxies_txt()` | 重写共享 proxies.txt（保留住宅行） |
| `restart_xray()` | 写配置 + SIGTERM 旧进程 + 启动新 xray |

### 修改守则
- 该进程在容器内独立运行，改动后需 `docker cp` 进容器 + 重启 warp-rotator 或等 6h 刷新周期。
- `resolve_host` 依赖 `data/gtm_overrides.json`（宿主机注入）——改解析逻辑前先读 `docs/OPERATIONS.md` 的 GTM 章节。
- 端口分配 = `BASE_PORT + 节点索引`，与 server 端读取一致，勿随意改。
- 测试：`test_airport_pool.py`（6 个单元测试）。

### 影响面
产出 `proxies.txt` 被 server 5s 热重载；错误配置会导致 xray 起不来（机场池空 → 回退 WARP）。

---

## 4. rotator.py — WARP 旋转器（独立进程）

### 职责
warp-rotator 容器主进程：WARP 注册/连接/旋转（`rotate_warp()`）、HTTP 控制服务
（`/rotate`、`/status`）、健康检查/定时轮换循环。

### 关键符号
| 函数 | 说明 |
|------|------|
| `rotate_warp(reason)` | 核心：换 WARP 注册 → 重连 → 验证公网 IP |
| `start_rotator_http_server()` | 仅 `/rotate` `/status` 两个端点（由引擎/人工调用） |
| `health_check_loop()` / `periodic_rotation_loop()` | B7 后台循环（默认关闭，env 控制） |
| `handle_rate_limit()` | 上游 429 时按指数退避重试 |

### 修改守则
- 本文件改动极少；若要调 WARP 旋转策略，先确认 `affinity_state` 的恢复引擎调用约定（`_recovery_rotate_warp` 桥接）。
- 与 server.py 共享网络命名空间（proxy-server 经 warp-rotator 网络出网），勿改容器网络结构。

---

## 5. rate_limits.py — 429 分类器（单函数模块）

`classify_upstream_429(response)`：把上游 429 响应体分类为
`quota` / `rate_limit` / `upstream_rate_limit` 之一，并提取 retry-after。
被 server.py 的 `decide_429_recovery()` 调用。改动需同步更新分类表与测试（test_server_smoke 覆盖）。

---

## 6. manager.py — 容器重建工具（独立）

`recreate_container()`：重建 warp-rotator 容器（WARP 卡死时的最后手段）。由 rotator.py 调用。
注意：`docker cp` 进去的脚本改这个文件后需手动同步到镜像。

---

## 7. 配置与构建文件

| 文件 | 作用 | 修改注意 |
|------|------|----------|
| `docker-compose.yml` | 双容器编排：proxy-server（8000）、warp-rotator；共享 data/ 卷；AIRPORT_*/PROXY_LIST 等 env | 改 env 后需 `docker compose up -d --force-recreate` |
| `Dockerfile.proxy` | proxy 镜像（FastAPI + affinity_state） | 只打包 server 侧依赖 |
| `Dockerfile.warp` | WARP 镜像：warp + xray + airport_sync + vendor/xray/ | COPY vendor/xray/ 与 airport_sync.py；entrypoint 先起 airport_sync --daemon |
| `templates/dashboard.html` | 仪表盘（/dashboard） | 双面板：Direct 亲和 + 会话亲和 |
| `pyproject.toml` / `setup.py` / `requirements.txt` | 依赖声明 | 保持三处一致 |
| `data/gtm_overrides.json` | GTM 域名→真实 IP 覆盖表（宿主机解析注入） | 上游 IP 变动时重新解析 |

---

## 8. 测试文件

| 文件 | 覆盖 | 运行方式 |
|------|------|----------|
| `test_affinity.py` | 引擎 51 测试（状态机/恢复/预算/重写） | `python -m pytest test_affinity.py -q`（宿主机即可） |
| `test_server_smoke.py` | 服务集成（429 分级、三 API、策略守卫） | 同上 |
| `test_airport_pool.py` | 机场池（load 合并/轮换/空池回退/advance/热重载/pin） | 同上 |
| `test.py` | 旧版脚本 | 历史遗留，可忽略 |

> 完整矩阵与断言看 `docs/TESTING.md`。
