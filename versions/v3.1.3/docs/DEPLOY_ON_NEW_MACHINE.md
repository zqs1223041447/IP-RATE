# 新电脑部署指南（DEPLOY_ON_NEW_MACHINE）

将本项目从开发机拷贝到**另一台电脑**使用的完整步骤。

---

## 1. 目标电脑前置要求

| 依赖 | 版本 | 说明 |
|------|------|------|
| Docker Desktop | 最新 | 核心运行环境 |
| （可选）Python 3.11+ | 3.11+ | 仅本地跑测试需要，跑容器不需要 |
| Cloudflare WARP 账号 | — | warp-rotator 容器内注册用（`warp-cli registration new`） |

---

## 2. 拷贝

将本压缩包解压到目标电脑任意目录（如 `D:\rotator-project`），**确保完整解压**（含 `templates/`、`data/`、`Dockerfile*`、`docker-compose.yml`）。

---

## 3. 配置住宅代理（必做）

编辑 `docker-compose.yml`，修改 proxy-server 的 `RESIDENTIAL_PROXY_URL`：

```yaml
- PROXY_LIST=${RESIDENTIAL_PROXY_URL:-socks5://你的用户名:你的密码@区域.proxy.socks5.webshare.io:1080}
```

或创建 `.env` 文件（推荐，不把凭据写进 yml）：
```bash
# .env
RESIDENTIAL_PROXY_URL=socks5://你的用户名:你的密码@区域.proxy.socks5.webshare.io:1080
```

> 若目标电脑有 xray 机场节点池，可写入 `data/proxies.txt`（当前为空=纯住宅模式）。

---

## 4. 首次启动

```bash
# 4.1 构建镜像（首次会拉基础镜像 + 装依赖，需几分钟）
docker compose build proxy-server warp-rotator

# 4.2 启动
docker compose up -d

# 4.3 验证
curl http://127.0.0.1:8000/health
# 期望：{"status":"healthy","database":"connected",...}
```

> **注意**：首次启动时 `data/` 下无 `metrics.db`/`affinity.db`，服务会自动创建。不要手动复制开发机的 db 文件（会带旧隔离/计费数据）。

---

## 5. 接入 OpenCode

OpenCode 客户端把 `OPENCODE_ZEN_BASE`（或对应配置）指向：

```
http://127.0.0.1:8000
```

- chat/completions → `/v1/chat/completions`
- Anthropic → `/v1/messages`
- Responses → `/v1/responses`

---

## 6. WARP 检查（可选但推荐）

```bash
# rotator 状态
curl http://127.0.0.1:8001/status
# 期望能看到 current_ip

# 手动换 IP 测试（走恢复引擎锁）
curl -X POST http://127.0.0.1:8000/api/affinity/rotate-direct
```

若 `current_ip` 为 null 或 rotate 总失败：
- 确认 WARP 服务账号有效（容器内 `warp-cli registration new` 需可联网）
- 确认容器有 `/dev/net/tun` 设备（compose 已配置 `devices: /dev/net/tun`）

---

## 7. 本地跑测试（可选）

```bash
pip install -r requirements.txt pytest fastapi httpx curl_cffi prometheus_client
python -m pytest test_affinity.py test_server_smoke.py -q
```

---

## 8. 常见坑

| 现象 | 原因 | 解决 |
|------|------|------|
| 容器起不来，报 WARP 相关 | 目标机无 /dev/net/tun 或 Docker Desktop 设置 | Docker Desktop → Settings → Resources → 确认共享/虚拟化；WSL2 后端需支持 tun |
| NEW_SESSION 返回 503 residential_unavailable | 住宅代理不可达或预算用完 | 检查 `.env` 凭据、网络、`/metrics` 里 budget 状态 |
| 启动后 health 但推理 429 | 上游配额/限流 | 属正常（quota 类 giveup），等冷却或换账号 |
| 改了代码不生效 | 只 build 了 proxy-server | `docker compose build proxy-server warp-rotator` 两个都 build |

---

## 9. 版本自检

```bash
# 确认运行的是带亲和恢复的版本
docker exec opencode_proxy_server ls /app/affinity_state.py   # 存在即正确
docker exec opencode_proxy_server grep -c "EgressSnapshot" /app/affinity_state.py  # >0
```
