# 云之家 AI 研发秘书（yunzhijia-bot）部署与交接手册

基于 FastAPI + SQLite + APScheduler + OpenAI Tool Calling 的研发群 AI 秘书，支持知识库只读检索、公共任务跟踪（分秒级截止联动提醒）、智能备忘录、共享环境占用锁、会议室预订与群公告管理。

---

## 一、远端服务器拉取代码

仓库地址：`https://github.com/tony800/yunzhijia-bot`

- **方式 A：远端服务器允许 `git` 时**
  ```bash
  git clone https://github.com/tony800/yunzhijia-bot.git
  cd yunzhijia-bot
  ```
  后续更新：
  ```bash
  git pull origin main
  ```

- **方式 B：远端服务器禁用了 `git.exe`（Windows）**
  在浏览器打开 `https://github.com/tony800/yunzhijia-bot`，点击 **`Code → Download ZIP`**，解压到目标目录（如 `D:\yunzhijia-bot`）即可；或使用 `curl` / PowerShell 下载压缩包：
  ```powershell
  Invoke-WebRequest -Uri "https://github.com/tony800/yunzhijia-bot/archive/refs/heads/main.zip" -OutFile "yunzhijia-bot.zip"
  Expand-Archive -Path "yunzhijia-bot.zip" -DestinationPath "D:\" -Force
  Rename-Item "D:\yunzhijia-bot-main" "yunzhijia-bot"
  ```

---

## 二、安装依赖（Python 3.10+）

```powershell
cd D:\yunzhijia-bot
py -m pip install -r requirements.txt
```
> 若为 Linux 服务器，将 `py` 替换为 `python3`。

---

## 三、配置文件说明（`.env`）

复制 `.env.example` 为 `.env`，按实际环境填写：

```powershell
copy .env.example .env
```

| 配置项 | 必填 | 说明 |
| :--- | :---: | :--- |
| `HOST` / `PORT` | 是 | 默认 `0.0.0.0:8765` |
| `YUNZHIJIA_ROBOT_ID` | 推荐 | 云之家群机器人管理页生成的 `robotId` |
| `YUNZHIJIA_SECRET` | 是 | 云之家群机器人配置的 `secret`（测试探测固定用 `test-secret`） |
| `YUNZHIJIA_VERIFY_SIGN` | 推荐 | 联调阶段可先设为 `false`，确认签名规则后改为 `true` |
| `YUNZHIJIA_WEBHOOK_URL` | **强推荐** | 云之家群自定义机器人 Webhook 地址；用于**定时提醒、任务截止提醒、大模型异步回推** |
| `YUNZHIJIA_EID` | 会议功能必填 | 云之家团队/企业 ID（`eid`） |
| `YUNZHIJIA_MEETING_SECRET` | 会议功能必填 | 「管理中心 - 系统设置 - 系统集成 - 资源授权」中「时间助手管理」的资源授权码（`resGroupSecret`） |
| `YUNZHIJIA_MEETING_BASE_URL` | 可选 | 云之家会议网关地址，默认 `https://www.yunzhijia.com` |
| `LLM_BASE_URL` | 是 | 公司 OpenAI 兼容大模型接口地址（如 `https://xxx/v1`） |
| `LLM_API_KEY` | 是 | 公司大模型 API Key |
| `LLM_MODEL` | 是 | 模型名称 |
| `KB_ROOT` | 按需 | 《智慧记业务架构》知识库根目录（默认 `D:\工作笔记\智慧记业务架构`） |
| `KB_ENGINE_DB` | 按需 | 知识库索引库路径（默认 `...\智慧记业务架构\_index\kb_engine.db`） |
| `BOT_DB_PATH` | 是 | 机器人业务库路径（默认 `D:\yunzhijia-bot\data\bot.db`，自动创建） |
| `DAILY_REMIND_TIMES` | 可选 | 每日巡检时间（如 `09:30,17:30`）；**仅当存在未完成任务时才发送** |

---

## 四、启动与本地验证

### 1. 启动服务
- **Windows**：直接双击运行 [start.bat](start.bat)（或执行 `py -m uvicorn app.main:app --host 0.0.0.0 --port 8765`）。
- **Linux**：
  ```bash
  nohup python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8765 > bot.log 2>&1 &
  ```

### 2. 健康检查与自动化测试
- 浏览器或 curl 访问 `http://127.0.0.1:8765/health`，确认 `"ok": true`。
- 运行全量端到端自测（使用临时测试库，不污染正式数据）：
  ```powershell
  py scripts\test_local.py
  py scripts\test_meeting.py
  py scripts\test_queries_and_no_emoji.py
  ```

### 3. 群内常用查询与会议例句
- 查备忘：`@需求助手 查一下我的备忘录` / `搜一下关于对账单的备忘录` / `今天有什么提醒`
- 查待办：`@需求助手 我有哪些待办` / `已逾期的待办` / `把第1条待办标记完成`
- 查详情/翻页：`@需求助手 打开第2条` / `下一页` / `查看 MEMO-001`
- 查会议室：`@需求助手 查一下带投影仪、能坐10人以上的会议室`
- 约会议：`@需求助手 明天下午2点在301会议室开抹零评审，1小时，叫@张三，提前15分钟提醒`
- 查/改/取消会议：`@需求助手 今天有什么会议` / `本周有什么会议` / `取消会议 <会议ID>`

---

## 五、云之家接入方式（推荐 WebSocket 长连接，无需公网地址）

### 方式 1：WebSocket 长连接模式（推荐 · 内网直接可用）
云之家「对话型」机器人创建页面中：
1. **消息接收地址**：直接填 `1` 即可跳过公网地址校验；
2. 复制页面下方的 **webhook地址**（形如 `https://www.yunzhijia.com/gateway/robot/webhook/send?yzjtype=0&yzjtoken=...`）填入 `.env` 的 `YUNZHIJIA_WEBHOOK_URL`，并保持 `YUNZHIJIA_WS_ENABLED=true`；
3. 启动 [start.bat](start.bat) 后，机器人会自动连接 `wss://<host>/xuntong/websocket?yzjtoken=...` 接收消息，并通过 webhook 地址把回复推回群里。**无需公网域名、无需反向代理。**

### 方式 2：HTTPS 回调模式（备选）
若使用企业网关反向代理，将 `https://<你的域名>/yunzhijia/callback` 转发至 `http://127.0.0.1:8765/yunzhijia/callback`（支持 3 秒内响应）。

---

## 六、Windows 后台常驻（开机自启）

推荐使用以下任一方式：
- **Windows 任务计划程序**：新建任务 → 触发器选「系统启动时」→ 操作选启动程序 `D:\yunzhijia-bot\start.bat`（勾选「不管用户是否登录都要运行」）。
- **NSSM 服务封装**：
  ```powershell
  nssm install YunzhijiaBot "C:\Windows\py.exe" "-m uvicorn app.main:app --host 0.0.0.0 --port 8765"
  nssm set YunzhijiaBot AppDirectory "D:\yunzhijia-bot"
  nssm start YunzhijiaBot
  ```

---

## 七、日常运维与常用接口

| 用途 | 地址 / 命令 |
| :--- | :--- |
| 查看服务健康状态 | `GET /health` |
| 查看公共任务列表 | `GET /api/tasks` |
| 查看备忘与定时提醒 | `GET /api/memos` |
| 查看环境占用 / 会议室台账 | `GET /api/tracker` |
| 手动触发一次未完成任务提醒 | `POST /api/remind/trigger` |
| 推送本地代码更新到 GitHub | `py scripts\github_api_push.py -m "更新说明"` |

### 常见排障
- **收到消息后群里没收到大模型回答**：检查 `.env` 中 `YUNZHIJIA_WEBHOOK_URL` 是否填写正确，以及本机能否访问 `LLM_BASE_URL`。
- **知识库查不到最新文档**：确认 `KB_ENGINE_DB` 指向最新的 `_index\kb_engine.db`。
- **云之家提示保存地址超时**：检查公网 HTTPS 网关是否正常转发到 `127.0.0.1:8765`，可在本地访问 `http://127.0.0.1:8765/health` 确认进程存活。
