# STATUS.md — 当前状态与下一步计划

> 本文件是**唯一的"现在"事实源**。每次开工前必读；每次工作完成后必须更新。
> 记录原则：可验证的事实（部署/测试/验证结果），不写猜测；下一步计划要可评审。

---

## 当前状态（2026-08-18，v3.1 机场池版）

### 部署与运行
- 双容器运行中：`opencode_proxy_server`（healthy，端口 8000）、`opencode_warp_rotator`（healthy，含 WARP + xray + airport_sync）。
- xray PID 134，20 个本地 SOCKS5 入口（10880-10899），airport_sync daemon 正常运行。
- 机场池：**19/20 节点可用**（10897 号节点探测失败被剔除），proxies.txt 已写入 19 节点。
- proxy server 热重载生效：`/metrics` proxy_pool configured=20（19 机场 + 1 住宅），当前轮换索引 6。
- 端到端验证（已通过）：REQ1 新会话 → 住宅 200；REQ2 续接 → 机场节点 200。

### 引擎与测试
- `test_affinity.py` 51/51 通过；`test_airport_pool.py` 6/6 通过。
- 引擎测试最近一次全绿：2026-08-18。

### 近期已完成的工作
1. 机场池并行化改造（airport_sync.py）：解析 8 workers 并行、探测 12 workers 并行、增量写 proxies.txt（首个可用节点 ~4s 上线，server 5s 热重载即用）。
2. GTM DNS 投毒绕行方案落地：宿主机解析真实 IP → `data/gtm_overrides.json` → airport_sync `resolve_host()` 使用。
3. quota 429 换节点（RECOVERY_ADVANCE）三条请求路径全部生效。
4. 文档体系建立：AGENTS.md + MODULES.md + STATUS.md + PROGRESS.md + VERSIONS.md。

---

## 下一步计划

| 优先级 | 事项 | 评审依据 | 状态 |
|--------|------|----------|------|
| P1 | 文档体系验收：按 AGENTS.md 规则完整走一遍（读状态→评审→开工→收尾三件事） | 新规则刚建立，需一次真实工作流验证 | 待做 |
| P2 | 10897 节点探测失败原因分析（剔除而非修复） | 该节点连续多轮 000；若为上游问题可永久剔除，若为偶发需重探 | 待做 |
| P2 | 机场池满负荷长稳测试（多会话连续续接，观察节点轮换与 429 分布） | 单次验证已过，需观测 1-2h 真实流量 | 待做 |
| P3 | 上游模型列表变更时 `/v1/models` 与 discovered_models 同步验证 | 上游 `Model {{model}} is not supported` 模板怪癖已见，需确认不影响新模型接入 | 待做 |
| P3 | 容器镜像版本与代码版本核对脚本化（防止再出现旧进程/旧代码误判） | 本次发现 docker restart 后旧日志误导排查 | 待做 |

---

## 阻塞项
- 无当前阻塞。
- 环境提示：Docker daemon 曾崩溃（com.docker.service），恢复方法见 `docs/OPERATIONS.md`；若再次出现 `ECONNREFUSED 172.21.196.225:8000`，按该文档恢复。

---

## 已知问题速记
- 10897 号机场节点不可用（探测 HTTP 000）。
- 机场节点 IP 有上游配额（~8h 冷却），19 节点轮换耗尽后回退 WARP 兜底（设计如此）。
- 上游对部分请求返回 `Model {{model}} is not supported`（上游模板怪癖，代理层正常）。
- `docker logs` 时间戳可能与容器时钟不一致，排查时以进程启动时间和文件 mtime 为准。
