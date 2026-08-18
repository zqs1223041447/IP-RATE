# PROGRESS.md — 工作进展时间线

> 每次工作完成后追加一条（日期、工作内容、结果、涉及文件、版本号）。
> 新条目加在顶部。只记录事实与结果，不写计划（计划在 STATUS.md）。

---

## 2026-08-18 — 文档体系建立 + 机场池并行化部署（v3.1.1）

- **工作内容**：
  1. 建立渐进式披露文档体系：根目录 `AGENTS.md`（工作流规则 + 文档索引）、`docs/MODULES.md`（模块地图）、`docs/STATUS.md`（当前状态）、`docs/PROGRESS.md`（本时间线）、`docs/VERSIONS.md`（版本快照机制）。
  2. airport_sync.py 并行化改造落地并部署：解析并行（8 workers）、探测并行（12 workers）、增量写 proxies.txt。
  3. 版本快照 v3.1.1 创建（versions/）。
- **结果**：
  - 冷启动实测：拉订阅 2.4s → 并行解析 23.6s（20 inbounds）→ xray 重启 → 并行探测 12.3s（19/20 可用），首个可用节点 ~4s 写入 proxies.txt（增量写生效，日志 `first usable node in1 10881`）。
  - 容器重启后新 daemon 正常（xray PID 134），proxy server 热重载池子 20 节点（19 机场 + 1 住宅）。
  - 部署验证通过：`/metrics` proxy_pool 可见；xray 探测 200。
- **涉及文件**：`airport_sync.py`、`AGENTS.md`、`docs/MODULES.md`、`docs/STATUS.md`、`docs/PROGRESS.md`、`docs/VERSIONS.md`、`versions/v3.1.1/`
- **版本**：v3.1.1

---

## 2026-08-18 — 机场池端到端联调（v3.1）

- **工作内容**：机场订阅同步 + xray 多节点 SOCKS5 池 + server 三出口路由改造 + GTM 投毒绕行 + quota 429 换节点。
- **结果**：
  - 实机验证：REQ1 新会话 → 住宅 200（cf-ray SEA）；REQ2 续接 → 机场节点 10880-10896 200（cf-ray PDX）。
  - GTM 黑洞（127.127.127.5 / 36.141.40.13）确认；宿主机解析真实 IP（43.159.6.170 / 114.94.203.35 / 114.94.203.80）注入 gtm_overrides.json，容器内 34/34 端口 TCP 可达。
  - `test_airport_pool.py` 6/6 通过；`test_affinity.py` 51/51 通过。
  - 同步 OpenCode-IP-Rotator/ 与 release/（zip 21.5MB）。
- **涉及文件**：`server.py`、`airport_sync.py`、`docker-compose.yml`、`Dockerfile.warp`、`data/gtm_overrides.json`、`test_airport_pool.py`、`README.md`
- **版本**：v3.1

---

## 2026-08-17 — 三次整改完成（历史，详见 docs/FINAL_REPORT.md）

- 27 节 16 问全部回答；51/51 引擎测试通过；删除 residential↔direct 互跳。
- 版本：v3.0

---

## 2026-08-16 — 早期工作（历史，详见 docs/HANDOFF.md）

- 初始双容器架构、WARP 旋转、住宅代理接入。
- 版本：v1.0-v2.x
