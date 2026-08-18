# STATUS.md — 当前状态与下一步计划

> 本文件是**唯一的"现在"事实源**。每次开工前必读；每次工作完成后必须更新。
> 记录原则：可验证的事实（部署/测试/验证结果），不写猜测；下一步计划要可评审。

---

## 当前状态（2026-08-18，v3.1.3 修复版）

### 部署与运行
- 双容器运行中：`opencode_proxy_server`（healthy，端口 8000）、`opencode_warp_rotator`（healthy，含 WARP + xray + airport_sync）。
- **宿主机访问恢复正常**：`curl 127.0.0.1:8000/health` → HTTP 200；dashboard 可访问。
- 机场池：**19/20 节点可用**（xray PID 125，20 inbounds），proxies.txt 19 节点，server 热重载 20 节点池（19 机场 + 1 住宅）。
- **探测恢复**：server 侧 xray 节点 19/19 有健康分与 egress_ip；`/api/proxy/test` 20/20 连通。
- 已修复根因：① warp-rotator 单独重建导致 proxy-server ns 绑定悬空（SandboxKey 空、断网）；② airport_sync 首轮拉订阅失败后等 6h 不重试（现 60s 重试 + DNS 兜底）。
- 镜像已固化 v3.1.2 模板 + v3.1.3 airport_sync（`docker compose build proxy-server` 后 recreate）。

### 引擎与测试
- `test_affinity.py` 51/51 通过；`test_airport_pool.py` 6/6 通过。
- 引擎测试最近一次全绿：2026-08-18。

### 近期已完成的工作
1. 运行时问题排查修复（v3.1.3）：ns 绑定悬空 + airport_sync 失败重试 + 订阅 DNS 兜底。
2. 仪表盘重构（v3.1.2）：三出口路径总览 + 限流事件表 + 亲和摘要；移除死功能 UI。
3. 机场池并行化改造（airport_sync.py）：解析 8 workers 并行、探测 12 workers 并行、增量写 proxies.txt。
4. GTM DNS 投毒绕行方案落地：宿主机解析真实 IP → `data/gtm_overrides.json` → airport_sync `resolve_host()` 使用。
5. quota 429 换节点（RECOVERY_ADVANCE）三条请求路径全部生效。

---

## 下一步计划

| 优先级 | 事项 | 评审依据 | 状态 |
|--------|------|----------|------|
| P2 | 机场池满负荷长稳测试（多会话连续续接，观察节点轮换与 429 分布） | 单次验证已过，需观测 1-2h 真实流量 | 待做 |
| P3 | 10897 节点探测失败原因分析（剔除而非修复） | 该节点连续多轮 000；若为上游问题可永久剔除 | 待做 |
| P3 | 文档体系验收：按 AGENTS.md 规则完整走一遍 | 新规则刚建立 | 待做 |
| P3 | 上游模型列表变更时 `/v1/models` 与 discovered_models 同步验证 | 上游模板怪癖已见，需确认不影响新模型接入 | 待做 |
| P3 | 容器镜像版本与代码版本核对脚本化 | 本次发现镜像会覆盖 docker cp 的模板/脚本，需重建固化 | 待做 |

---

## 阻塞项
- 无当前阻塞。

---

## 已知问题速记
- **重建陷阱**：warp-rotator 单独重建会使 proxy-server ns 绑定悬空（断网 + 端口失效）；必须 compose 一起重建，见 `docs/OPERATIONS.md` §1。
- **docker cp 陷阱**：docker cp 修改容器内代码/模板会被镜像重建覆盖；固化需 `docker compose build`（本次已固化 v3.1.2 模板 + v3.1.3 airport_sync）。
- 10897 号机场节点不可用（探测 HTTP 000）。
- 机场节点 IP 有上游配额（~8h 冷却），19 节点轮换耗尽后回退 WARP 兜底（设计如此）。
- 上游对部分请求返回 `Model {{model}} is not supported`（上游模板怪癖，代理层正常）。
- `docker logs` 时间戳可能与容器时钟不一致，排查时以进程启动时间和文件 mtime 为准。
