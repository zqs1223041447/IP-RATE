# STATUS.md — 当前状态与下一步计划

> 本文件是**唯一的"现在"事实源**。每次开工前必读；每次工作完成后必须更新。
> 记录原则：可验证的事实（部署/测试/验证结果），不写猜测；下一步计划要可评审。

---

## 当前状态（2026-08-18，v3.1.2 仪表盘重构版）

### 部署与运行
- 双容器运行中：`opencode_proxy_server`（healthy，端口 8000）、`opencode_warp_rotator`（healthy，含 WARP + xray + airport_sync）。
- 机场池：20 节点配置（19 机场 + 1 住宅）；airport_sync daemon 与 xray（PID 134）运行正常，10881 节点实测出口 IP 103.151.173.102。
- proxy server 侧健康探测异常：所有节点 consecutive_fails≈95、egress_ip 为空（容器内直连节点实测正常）→ **探测口径问题待查**（P2）。
- **宿主机访问 8000 端口失败**（curl HTTP 000，wslrelay 秒拒；容器内自访问正常）→ **端口转发异常待恢复**（P1，影响本机打开 dashboard）。
- 仪表盘 v3.1.2 已部署（docker cp 至运行容器，md5 一致）：新增出口路径总览、限流事件表；移除死功能 UI（egress 模式/静态模式/forge）。

### 引擎与测试
- `test_affinity.py` 51/51 通过；`test_airport_pool.py` 6/6 通过。
- 引擎测试最近一次全绿：2026-08-18。

### 近期已完成的工作
1. 仪表盘重构（v3.1.2）：三出口路径总览 + 限流事件表 + 亲和摘要；移除死功能 UI；修正过时文案。
2. 机场池并行化改造（airport_sync.py）：解析 8 workers 并行、探测 12 workers 并行、增量写 proxies.txt。
3. GTM DNS 投毒绕行方案落地：宿主机解析真实 IP → `data/gtm_overrides.json` → airport_sync `resolve_host()` 使用。
4. quota 429 换节点（RECOVERY_ADVANCE）三条请求路径全部生效。

---

## 下一步计划

| 优先级 | 事项 | 评审依据 | 状态 |
|--------|------|----------|------|
| P1 | 修复宿主机 → 8000 端口转发（wslrelay 秒拒，容器内正常）；恢复后浏览器验证新 dashboard 完整渲染 | 本次实测 HTTP 000；可能为 Docker daemon 崩溃后遗症 | 待做 |
| P2 | proxy server 侧节点探测全失败原因分析（容器内直连 10881 正常，server 探测 consecutive_fails≈95） | 探测口径影响 dashboard 健康分显示（当前 0/19） | 待做 |
| P3 | 文档体系验收：按 AGENTS.md 规则完整走一遍 | 新规则刚建立 | 待做 |
| P3 | 10897 节点探测失败原因分析（剔除而非修复） | 该节点连续多轮 000 | 待做 |
| P3 | 机场池满负荷长稳测试（多会话连续续接） | 单次验证已过，需观测 1-2h | 待做 |

---

## 阻塞项
- 宿主机 8000 端口转发异常（wslrelay），容器内服务本身健康。恢复方法：重启 Docker Desktop / com.docker.service，见 `docs/OPERATIONS.md`；若再次出现 `ECONNREFUSED 172.21.196.225:8000`，按该文档恢复。

---

## 已知问题速记
- 宿主机访问 dashboard 异常（见阻塞项）；容器内访问正常。
- 10897 号机场节点不可用（探测 HTTP 000）。
- 机场节点 IP 有上游配额（~8h 冷却），19 节点轮换耗尽后回退 WARP 兜底（设计如此）。
- 上游对部分请求返回 `Model {{model}} is not supported`（上游模板怪癖，代理层正常）。
- `docker logs` 时间戳可能与容器时钟不一致，排查时以进程启动时间和文件 mtime 为准。
