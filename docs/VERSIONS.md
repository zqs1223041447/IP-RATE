# VERSIONS.md — 版本历史与源码快照机制

> 目标：**保留各版本源码**，任何时刻可回溯到某个版本的完整可运行源码。
> 本项目非 git 仓库（未初始化），采用目录快照机制；若未来初始化 git，本机制可停用并迁移。

---

## 1. 快照机制（打快照的三步）

1. **版本号**：语义化 `vX.Y.Z`（大功能 / 小功能 / 修复），在 README 顶部更新。
2. **建目录**：`versions/vX.Y.Z/` 存放当时全部源码（含 docker-compose、Dockerfile、templates、data/gtm_overrides.json），**不含**运行时产物（data/*.db、data/proxies.txt）与 vendor/xray 二进制。
3. **登记**：本文件"版本表"加一行 + `docs/PROGRESS.md` 追加时间线条目。

> 规则 1.3（AGENTS.md）：源码有实质改动 → 更新版本快照。

## 2. 快照内容清单

```
versions/vX.Y.Z/
├── *.py                    # server / affinity_state / rotator / airport_sync / rate_limits / manager
├── Dockerfile / Dockerfile.proxy / Dockerfile.warp
├── docker-compose.yml
├── requirements.txt / pyproject.toml / setup.py
├── templates/dashboard.html
├── data/gtm_overrides.json # 配置文件（GTM 覆盖表）
└── docs/                   # 当时的文档快照（可选，推荐）
```

## 3. 三处同步 + 发布 zip（每次源码改动必做）

```powershell
# 1) 分发副本
Copy-Item *.py docker-compose.yml Dockerfile* requirements.txt pyproject.toml setup.py "OpenCode-IP-Rotator\" -Force
Copy-Item templates\dashboard.html "OpenCode-IP-Rotator\templates\" -Force

# 2) 发布包
Copy-Item * "release\opencode-ip-rotator\" -Force -Recurse

# 3) 重新打包 zip（版本号保持一致）
Compress-Archive -Path "release\opencode-ip-rotator\*" -DestinationPath "release\opencode-ip-rotator.zip" -Force
```

> 注意：发布 zip 约 21MB（含 vendor/xray 二进制），构建时若拉不到镜像可解压使用。

## 4. 版本表

| 版本 | 日期 | 变更摘要 | 快照目录 |
|------|------|----------|----------|
| v1.0-v2.x | 2026-08-16 | 初始双容器架构、WARP、住宅代理（详见 HANDOFF.md） | 未建档（历史） |
| v3.0 | 2026-08-17 | 三轮整改：RULE A/B 落地、删互跳、51 测试全绿（详见 FINAL_REPORT.md） | 未建档（历史） |
| v3.1 | 2026-08-18 | 机场池：订阅同步 + xray 多节点 + 热重载 + quota 429 换节点 + GTM 绕行 | `versions/v3.1/` |
| v3.1.1 | 2026-08-18 | 机场池并行化：解析 8w / 探测 12w / 增量写 proxies.txt | `versions/v3.1.1/` |
| v3.1.2 | 2026-08-18 | 仪表盘重构：新增出口路径总览、限流事件表；移除死功能 UI（egress 模式/静态模式/forge）；修正过时文案与版本徽章 | `versions/v3.1.2/` |
| v3.1.3 | 2026-08-18 | 修复：airport_sync 拉订阅 DNS 兜底（DoH/override + `--resolve`）+ 失败 60s 重试（原等 6h 导致 xray 起不来）；重建 ns 绑定陷阱排查记录 | `versions/v3.1.3/` |

## 5. 容器与镜像版本核对

代码版本 ≠ 镜像版本 ≠ 运行中代码。核对方法（`docs/OPERATIONS.md` 有完整版）：

```powershell
# 容器内实际运行的代码是否与 versions/ 一致
docker exec opencode_warp_rotator md5sum /app/airport_sync.py
docker exec opencode_proxy_server md5sum /app/server.py
# 与根目录文件 md5 对比；不一致 = 容器跑旧代码，需 docker cp / 重建
```
