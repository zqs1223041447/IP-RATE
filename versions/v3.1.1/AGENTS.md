# AGENTS.md — 工作流与知识库索引

> 本项目是 AI 代理长期运维仓库。**遵守下面的工作流规则是本仓库的最高优先级约定。**
> 文档体系采用**渐进式披露**：本文件只放"必须遵守的规则 + 索引"，细节一律在各 docs/ 文档中。

---

## 0. 开工前必读（第一条规则）

**任何工作开始前，必须先读 `docs/STATUS.md`（当前状态）与 `docs/PROGRESS.md`（进展时间线），
据此评审"计划中的下一步"是否仍然成立、是否已被环境变化推翻，然后才动手。**

评审要点：
1. `docs/STATUS.md` 的 `下一步计划` 是否仍然有效（部署环境、上游行为是否已变）；
2. 是否有新的阻塞项或新需求需要优先插入；
3. 确认当前运行的容器/镜像与代码版本一致（见 `docs/OPERATIONS.md` 核对方法）。

---

## 1. 每次工作完成后必须做的三件事（第二条规则）

1. **更新 `docs/STATUS.md`**：当前状态（部署/测试/验证结果）、本轮的 `下一步计划`（含评审依据）；
2. **追加 `docs/PROGRESS.md`**：时间线一条（日期、工作内容、结果、涉及文件、版本号）；
3. **若源码有实质改动**：按 `docs/VERSIONS.md` 的约定创建/更新版本快照。

> 允许"未完成的工作"存在，但必须把"停在哪、为什么停、下一步做什么"写清楚，方便下一位接手者（人或 AI）无缝续接。

---

## 2. 文档索引（渐进式披露入口）

| 文档 | 用途 | 何时读 |
|------|------|--------|
| `docs/STATUS.md` | **当前状态 + 下一步计划**（唯一的"现在"事实源） | 每次开工前必读 |
| `docs/PROGRESS.md` | 工作进展时间线（做了什么、结果如何） | 开工前、做交接时 |
| `docs/MODULES.md` | **代码模块地图**：每个文件的职责、关键函数、修改方式与测试方法 | 改任何代码前必读对应章节 |
| `docs/VERSIONS.md` | 版本历史 + 源码快照机制 | 发布/打快照时 |
| `docs/ARCHITECTURE.md` | 核心架构、状态机、EgressSnapshot 等设计 | 深入理解 affinity_state/server 时 |
| `docs/OPERATIONS.md` | 运维手册：env 变量、命令、故障排查 | 部署/排障/核对版本时 |
| `docs/TESTING.md` | 测试矩阵与运行方法 | 跑测试前 |
| `docs/DEPLOY_ON_NEW_MACHINE.md` | 新机器完整部署步骤 | 迁移/重建环境时 |
| `docs/HANDOFF.md` | 历史交接摘要（2026-08-16） | 回顾早期工作 |
| `docs/FINAL_REPORT.md` | 三轮整改报告 + 27 节 16 问 | 历史存档 |
| `README.md` | 对外概述（业务规则、快速开始、运维速查） | 第一次接触项目 |

---

## 3. 修改代码时的守则

1. **先读 `docs/MODULES.md` 对应文件章节**，了解该文件职责、依赖方向、修改影响面；
2. **遵守业务规则**（README §2：RULE A/B、无 ping-pong、有上限），这些是不可违反项；
3. 改完**跑对应测试**（`docs/TESTING.md` 有矩阵），部署后按 `docs/OPERATIONS.md` 核对；
4. 源码有实质改动 → 更新版本快照（规则 1.3）；
5. **三处同步**：`OpenCode-IP-Rotator/`（分发副本）、`release/opencode-ip-rotator/`（发布包）与根目录保持一致，改动后同步并重新打 zip（`docs/VERSIONS.md` 有命令）。

---

## 4. 环境速记（防止踩坑）

- 双容器：`opencode_proxy_server`（FastAPI，8000）、`opencode_warp_rotator`（WARP + xray + airport_sync）。
- PowerShell 内联 python/curl 会破坏 `$`/引号 → 用 `curl.exe`、脚本文件 `docker cp` 进容器执行。
- 宿主机访问代理服务用 `http://127.0.0.1:8000`（`--noproxy "*"`）。
- 机场 GTM 域名在 WARP 源下 DNS 被投毒（127.127.127.5）→ 靠 `data/gtm_overrides.json` 宿主机解析注入。

详细见 `docs/OPERATIONS.md`。