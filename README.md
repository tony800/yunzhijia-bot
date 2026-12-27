# 云之家团队知识与公共需求跟踪机器人

部署在当前 Windows 服务器上的独立服务（`D:\yunzhijia-bot`），只读接入 `D:\工作笔记\智慧记业务架构` 知识库。

## 1. 配置 `.env`

复制 `.env.example` 为 `.env` 并填写：
- `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`：公司标准 OpenAI 兼容大模型接口。
- `YUNZHIJIA_WEBHOOK_URL`：群自定义机器人 Webhook（用于大模型异步回复、每日任务定时提醒、定时公告播报）。
- `YUNZHIJIA_SECRET`：云之家群机器人配置页生成的 Secret。联调通过后可将 `YUNZHIJIA_VERIFY_SIGN=true`。

## 2. 启动与自测

```bat
start.bat
```

运行本地自动化验证：
```powershell
py scripts\test_local.py
```

## 3. 公网 HTTPS 暴露（二选一）

云之家要求填写 `https://.../yunzhijia/callback`：

- **有公网域名/IP**：使用 Caddy 一行反代自动签发 HTTPS 证书（`Caddyfile`）：
  ```caddyfile
  bot.your-company.com {
      reverse_proxy 127.0.0.1:8765
  }
  ```
- **内网服务器无公网 IP**：通过企业网关/Nginx 映射，或使用 `frp` / `cloudflared` 穿透到 `http://127.0.0.1:8765`。

## 4. Windows 后台常驻

推荐使用 **NSSM** 或 **Windows 任务计划程序**（触发器：系统启动时，操作：`D:\yunzhijia-bot\start.bat`）保证服务长期运行。
