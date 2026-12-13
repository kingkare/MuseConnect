<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect — 单容器直连 Meta muse.ai，一站接入 6 大 IM 平台、beUI 控制台与 ACP v1 IDE">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Single%20Container-0f4c45.svg?style=flat-square" alt="Docker Single Container">
  <a href="https://beui.dev/"><img src="https://img.shields.io/badge/WebUI-beUI-14534b.svg?style=flat-square" alt="WebUI: beUI"></a>
  <img src="https://img.shields.io/badge/IM-6%20Platforms%20%7C%202API%20%7C%20ACP%20v1-244a42.svg?style=flat-square" alt="6 IM Platforms, 2API and ACP v1">
</p>

<p align="center">
  <a href="#界面一览">界面一览</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速启动">快速启动</a> ·
  <a href="#进阶接入与命令">进阶接入</a> ·
  <a href="#致谢与开源协议">协议</a>
</p>

**MuseConnect** 是面向个人自托管的单容器网关：复用 `muse-cli` 加密 **Noise-XX WebSocket** 直连 Meta [`muse.ai`](https://muse.ai/)（无需无头浏览器），一站接入 **QQ（OneBot v11）**、**官方 QQ Bot**、**Telegram**、**飞书 / Lark**、**钉钉**、**Discord**、**OpenAI / Anthropic 兼容 API（2API）**、内置 **[beUI](https://beui.dev/) 热更新控制台**与 **ACP v1 IDE**，支持自定义多提供方 TTS、处理中插话、YOLO 自动审批、主动消息转发与严格仅走代理防泄漏。

---

## 界面一览

<p align="center">
  <img src="./assets/readme/console-overview.png" width="100%" alt="MuseConnect beUI 控制台总览：Muse 上游网关、6 大 IM 接入渠道、语音多模态及代理状态">
</p>

| 热更新系统设置（`/settings`） | 关于与检查更新（`/about`） |
| :---: | :---: |
| <img src="./assets/readme/console-settings.png" width="100%" alt="系统设置页：可视化管理 6 大 IM 平台、语音与 ACP 参数，保存即热生效"> | <img src="./assets/readme/console-about.png" width="100%" alt="关于与更新页：运行环境、GitHub Release 一键检查更新与开源致谢"> |

| 主动推送与主动下发（`/push`） | ACP v1 IDE 接入与桥接（`/acp`） |
| :---: | :---: |
| <img src="./assets/readme/console-push.png" width="100%" alt="主动推送页面：6 平台开关、转发范围策略、群聊与话题订阅及主动下发"> | <img src="./assets/readme/console-acp.png" width="100%" alt="ACP 接入页面：一键生成 Zed 与 Codeg 本机或远程 Docker 桥接配置"> |

---

## 核心能力

| 模块 | 机制与亮点 |
| :--- | :--- |
| **免浏览器直连** | `hatch_sess` Cookie + Noise-XX WSS（支持多片 Noise 分帧与原生图文/大文件分片上传），单容器仅含 Python 3.11 + FFmpeg；控制台在线校验热更新 Cookie，失效自动告警。 |
| **多账号与额度** | 按标签页切换 Muse 账号，分别管理会话、附件和审批；预览本周剩余比例、重置时间和额外词元。 |
| **6 大 IM 平台** | **QQ OneBot v11**（NapCat/Lagrange，图文文件/纯文本排版）、**官方 QQ Bot**（OpenAPI v2 WS + Ed25519 Webhook）、**Telegram**（`/sync` 菜单、HTML 安全降级、表情审批、论坛话题）、**飞书 / Lark**（长连接 + AES Webhook）、**钉钉**（Stream 长连接、双向图文文件、@引用、占位撤回、多条回复拆分）、**Discord**（Gateway v10 + SOCKS5/HTTP 代理）。 |
| **OpenAI / Anthropic 2API** | 提供 `/v1/chat/completions`、`/v1/messages`、`/v1/responses`、`/v1/files`、`/v1/conversations`，可直接接入 **Claude Code**、Codex CLI、Cherry Studio；支持旁支对话隔离（`muse-side` / `muse-main` / `muse-ephemeral`）、`conversation_id` 持久化复用、大文本文件上传引用、工具调用 Schema 校验、限速与退避重试（详见 [docs/API.md](./docs/API.md)）。 |
| **多模态与自定义 TTS** | 支持全端双向图片/文件上传与云端工作区直传；OpenAI 兼容 STT；可扩展多提供方 TTS（免费 `edge`、**Cartesia Sonic**、**OpenAI 兼容**、**ElevenLabs**、**通用自定义 HTTP 模板**），控制台支持在线试听测试。 |
| **插话、YOLO 审批与主动推送** | 回复期间可直接发送下一句（`MUSE_INTERJECT_ENABLED`，IM 与 Web 对话台均支持）；可选 **YOLO 模式**（`MUSE_YOLO_MODE` / `/yolo on`）自动批准 Muse 文件上传与操作审批；自动监听主对话与子对话转发延迟回复，支持 `/push here` 订阅与 `/info` 多维查询。 |
| **热更新控制台、ACP 与代理** | 控制台「系统设置」（`/settings`）持久化到 SQLite，支持 6 平台、语音、2API、Muse 与 ACP 全量免重启热更新；完整对齐 `museai-acp`（10 个本地沙箱工具、MCP 桥接、远程 Docker 桥接）；统一 `ProxyManager` 强制 `trust_env=False`，`PROXY_ONLY` 缺代理即拦截绝不直连。 |

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="MuseConnect 系统架构图：6 大 IM 与 ACP 入口、单容器动态热配置路由与 ProxyManager 边界、外部上游服务">
</p>

---

## 快速启动

### Docker 单容器（推荐）

```bash
git clone https://github.com/znc15/MuseConnect.git && cd MuseConnect
cp .env.example .env                     # 修改 ADMIN_TOKEN；体验可先设 MUSE_CONNECT_MOCK=true
mkdir -p data && docker compose up -d --build
```

> Linux 若遇卷权限问题，先执行 `sudo install -d -o 10001 -g 10001 -m 0700 data`。

打开 [本地控制台](http://127.0.0.1:8080)，进入 **账号管理**（`/cookie`），在「服务账号」上点「登录 Muse」。粘贴 `muse.ai` 的 `hatch_sess`，点「验证并保存」。在 **系统设置**（`/settings`）中启用并配置 IM 平台，保存后立即生效。

### 同时使用多个 Muse 账号

1. 在「账号管理」点「添加账号」，填写可选备注，粘贴另一个账号的 Cookie 并验证。点账号旁的「…」可修改备注、重新验证或更新同一身份的登录。
2. 点右上角账号名切换。选择仅对当前标签页生效，刷新页面后仍保留。可以在两个标签页分别使用工作和个人账号。切换前会验证目标账号，切回时恢复该页内未发送的草稿和附件。IM、主动推送、ACP 和 `/v1` 继续使用服务账号。
3. 在「总览」或「账号管理」查看本周额度。页面可见时，当前账号的额度约每 5 分钟自动更新；可单独刷新或点「刷新全部额度」。刷新失败时保留上次成功读数并显示时间。Mock 模式使用模拟额度和临时账号。
4. 移除附加账号前，先在使用它的标签页切换账号或关闭页面，再点「… → 移除账号」。移除会清除已保存的登录，保留 Muse 云端对话和本机历史文件。

所有账号由同一控制台管理员管理。请保护 `ADMIN_TOKEN` 和数据目录。服务账号沿用原有 Cookie 配置；附加账号的 Cookie 加密保存在 `muse_connect.db` 中。迁移时一并备份数据目录中的 `muse-cli/profiles.key` 和 `profiles/`。

### 管理对话和消息

在**对话台**左侧按名称筛选，手机上先点「切换对话」。选中侧边对话后，点右上角「…」可重命名、置顶或归档。归档后仍可查看和复制历史消息；选中「已归档」中的对话，点「恢复对话」即可继续聊天。

将鼠标移到消息上可复制原文或引用到输入框，触屏上操作按钮直接显示。点最新回答旁的「重新生成」并确认，会在同一对话追加一条改写请求，保留原回答。发送失败可带原附件「重新发送」，或点「取回草稿」再编辑。

### 查找旧消息并继续对话

在**对话台**右上角点击搜索图标，或进入**信息查询 → 历史搜索**。从侧边对话打开时默认搜索该对话，也可切换到「全部对话」。输入关键词后，点「查看原文」阅读命中消息和前后文，点「复制原文」复制这条消息的完整文本。搜索结果可分批展开，最多显示 50 条。

点「进入对话」回到对应会话继续聊天。对话台默认显示最近 50 条消息，向上滚动后可「加载更早消息」，在输入区点「回到最新」返回末尾。

### YOLO 自动审批

切到服务账号，在 **审批管理** 点「开启 YOLO」，或由 IM 管理员发送 `/yolo on`。开启后，现有和后续待审批请求都会自动选择允许，优先「允许一次」。点「关闭 YOLO」或发送 `/yolo off` 恢复人工处理。附加账号仍由各自的审批页处理。

看到「Muse 读取审批超时」时，MuseConnect 正在向 Muse 获取待审批列表。即使启用 YOLO，也要先取得请求 ID 和可用选项。列表读取超过 5 秒后会在后台重试，恢复后继续放行，无需手动批准。提交结果未确认时，系统会重新检查请求是否仍在等待，再决定是否重试。已拒绝或已过期的请求按 Muse 返回的状态记录。

### 导出排障日志

1. 复现问题后，切到出问题的账号，打开 **实时日志**，点「暂停更新」固定当前列表。后台仍会记录新事件。
2. 选择故障时段和类别。例如排查 YOLO 时选「审批」，保留全部级别，就能同时看到超时、恢复和最终结果。也可以按渠道、级别、错误码或会话 ID 筛选。
3. 点 **导出脱敏日志** 下载 JSON，把文件、复现步骤和故障发生的本地时间（含时区）发给维护者。每个账号保留最近 1,000 条，导出包含全部匹配项，无需逐页展开。页面按浏览器本地时间显示，文件使用 UTC。

文件包含版本、导出时可用的运行状态、事件时间、错误码、耗时、重试和投递统计。会话和审批 ID 使用文件内代号；聊天正文、审批内容、附件名、账号、Cookie、令牌和代理地址均从导出中移除。日志只下载到本机。

### 核对待保存的设置

进入**系统设置**，编辑后点「查看修改」跨分类核对变更，按项撤销或全部撤销。密钥只显示新增、替换或清除状态。点「保存并热生效」一次提交；保存前切换页面、刷新或退出登录会提示确认。

### 本地开发

```bash
uv sync && uv run muse-connect run --mock --host 127.0.0.1 --port 8080
# 前端热重载（可选）：cd web && npm ci && npm run dev
```

---

## 进阶接入与命令

<details>
<summary><b>6 大 IM 平台接入要点（亦可在 Web 控制台 /settings 直接热配置）</b></summary>

- **QQ（OneBot v11）**：NapCatQQ / Lagrange 推荐反向 WS 指向 `ws://<地址>:8080/onebot/v11/ws`（`ONEBOT_ENABLED=true`、`ONEBOT_ACCESS_TOKEN`）。
- **官方 QQ Bot**：填入 `QQ_BOT_APP_ID` 与 `QQ_BOT_CLIENT_SECRET`，支持 `websocket` 或 `webhook`（回调路径 `/webhooks/qq-bot`，自动完成 Ed25519 验签与 `op=13` 校验）。
- **Telegram**：填入 `TELEGRAM_BOT_TOKEN`（长轮询），自动同步分作用域命令菜单，支持表情审批与论坛话题隔离。
- **飞书 / Lark**：填入 `FEISHU_APP_ID` 与 `FEISHU_APP_SECRET`，默认 `long_connection` 免公网域名直连；也支持 `webhook`（`/webhooks/feishu`，支持 AES-256-CBC 解密）与 `FEISHU_DOMAIN=lark`。
- **钉钉**：填入 `DINGTALK_CLIENT_ID` 与 `DINGTALK_CLIENT_SECRET`（及可选 `DINGTALK_ROBOT_CODE`），使用官方 Stream 长连接免公网域名；支持双向图片/文件、@引用、多条回复拆分与思考占位撤回（后台需开通 `qyapi_robot_sendmsg` 与 `qyapi_base`，钉盘回调需 `Storage.DownloadInfo.Read`）。
- **Discord**：填入 `DISCORD_BOT_TOKEN`，支持 DM/频道 `@`、附件与代理（开启 SOCKS5/HTTP 代理即可稳定直连）。

</details>

<details>
<summary><b>OpenAI / Anthropic 兼容 API（2API：Claude Code / Codex CLI / Cherry Studio）</b></summary>

在控制台 **系统设置 → API 兼容** 生成并保存密钥（或配置 `.env` 的 `API_KEYS`），在 **API 接入（`/api-access`）** 查看一键复制示例与旁支会话列表：

```bash
# Claude Code 示例（默认旁支隔离，后台小模型走临时旁支用后即删）
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_AUTH_TOKEN="sk-muse-你的密钥"
export ANTHROPIC_MODEL=muse-side
export ANTHROPIC_DEFAULT_HAIKU_MODEL=muse-ephemeral
claude
```

- **会话模式**：`muse-side`（按逻辑会话复用独立旁支，不污染主对话）、`muse-main`（共享主对话）、`muse-ephemeral`（单次临时旁支，用后自动回收）；支持请求体 `conversation_id` 与 `/v1/conversations` 持久复用同一上游对话。
- **文件上传与工具调用**：支持 `/v1/files`（`.txt`/`.md`/`.json`，UTF-8）、`muse_files` 与 Multipart 上传大段提示词；支持 `tools` / `tool_choice` / `parallel_tool_calls` 与 JSON Schema 校验及流式工具调用。完整接口文档见 [docs/API.md](./docs/API.md)。

</details>

<details>
<summary><b>主动推送与主动发送（/push）</b></summary>

在任意已接入 IM 的私聊、群聊或 Telegram/飞书话题发送 **`/push here`** 即可一键订阅 Muse 主动消息；也可在控制台 **主动推送（`/push`）** 页面开关 6 平台渠道、切换 `all_unhandled` / `proactive_only` 或直接主动下发通知。默认涵盖全部 6 大平台，仅向已启用且在线的频道发送。

**Telegram 链接卡片**：Muse 的外部链接卡片会显示为可点击的网址。卡片晚于正文到达时，能关联到本轮的链接会补发到原聊天或话题，无需订阅 `/push here`。

**钉钉长任务**：如果 Muse 先说「正在整理」，稍后才生成结果或文件，能关联到本轮的后续回复会直接送回原私聊或群，无需订阅 `/push here` 或开启 YOLO。手动模式下，请到「审批管理」处理待审批任务。钉钉明确返回会话过期时，服务会用机器人 OpenAPI 继续投递，请确保已开通 `qyapi_robot_sendmsg`。

本轮返回后，服务按 `MUSE_REPLY_TIMEOUT_SEC`（默认 240 秒）继续跟踪。收到新的用户消息后，旧轮次只接收带明确关联的结果。跟踪记录保存在当前进程内，建议在长任务完成后再重启。定时提醒等主动消息仍按推送配置转发。

```dotenv
PROACTIVE_PUSH_ENABLED=true
PROACTIVE_PUSH_TARGETS=qq,qq_bot,telegram,feishu,dingtalk,discord
PROACTIVE_PUSH_ROUTES=qq:group:999888,telegram:group:-100123:topic:42
PROACTIVE_FORWARD_MODE=all_unhandled
```

</details>

<details>
<summary><b>ACP v1 IDE 接入（Zed / Codeg / 远程 Docker 桥接）</b></summary>

```bash
uv run muse-connect print-zed-config --mock                           # 本机模拟测试（正式去掉 --mock）
uv run muse-connect print-zed-config --remote http://127.0.0.1:8080   # 远程桥接 Docker
uv run muse-connect print-codeg-config --remote http://127.0.0.1:8080 # Codeg 分发 JSON
```

在编辑器中粘贴配置（桥接模式将 `ACP_REMOTE_TOKEN` 替换为 `ADMIN_TOKEN`），发 `/status` 验证；控制台 **ACP 接入（`/acp`）** 可在线生成配置并清理远程线程。

</details>

<details>
<summary><b>出站代理（仅走代理）、语音（STT / 多提供方 TTS）与 YOLO 模式</b></summary>

在控制台 **网络代理（`/proxy`）** 与 **系统设置 → 语音与多模态 / Muse 行为** 可在线配置、试听并热生效：

```dotenv
PROXY_ENABLED=true
PROXY_ONLY=true                                # 缺代理直接拦截，绝不回退直连
HTTPS_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,::1,host.docker.internal
STT_API_BASE_URL=https://api.openai.com/v1
STT_API_KEY=你的STT密钥
TTS_PROVIDER=edge                              # 可选：edge | cartesia | openai | elevenlabs | custom
TTS_DEFAULT_MODE=auto
MUSE_INTERJECT_ENABLED=true                    # 回复期间直接发送下一句（插话）
MUSE_YOLO_MODE=false                           # true 自动批准服务账号的全部 Muse 审批请求
```

</details>

<details>
<summary><b>IM 斜杠命令速查</b></summary>

| 分类 | 命令 | 说明 |
| :--- | :--- | :--- |
| **会话** | `/help` · `/new [标题]` · `/voice [auto\|on\|off]` · `/pick <序号>` | 帮助、新建独立侧边对话、切换语音模式、选择 Muse 快捷选项 |
| **切换（管理员私聊）** | `/main` · `/chats` · `/thread <序号或ID>` | 主对话与历史侧边对话切换（Telegram 带快捷按钮） |
| **信息查询** | `/info [session\|files\|muse\|tasks\|goals\|mail\|connectors\|activity\|search 词]` | 会话/文件（通用）与账号/任务/目标/邮件/动态（管理员私聊） |
| **主动推送（管理员）** | `/push [status\|on\|off\|here\|unbind\|mode all\|proactive\|test]` | 查看/启停转发、订阅当前聊天或话题、发送测试推送 |
| **运维与审批（管理员）** | `/status` · `/proxy [only on\|off]` · `/sync` · `/approve <ID> <yes\|no>` · `/yolo [on\|off\|status]` | 运行状态、远程代理切换、同步 Telegram 菜单、人工审批与 YOLO 自动审批开关 |

</details>

---

## 安全提示

> [!WARNING]
> **非官方客户端**：MuseConnect 通过 [`muse-cli`](https://github.com/nikships/muse-cli) 访问 `muse.ai` 非官方协议，仅限**个人自托管**，勿用于批量抓取或转售。暴露公网时务必使用高强度 `ADMIN_TOKEN` 与 HTTPS/WSS，并关闭 `/api/events` 反代缓冲。

## 致谢与开源协议

- [nikships/muse-cli](https://github.com/nikships/muse-cli)（Noise-XX 协议层） · [ana52070/museai-acp](https://github.com/ana52070/museai-acp)（ACP 架构参考） · [beUI](https://beui.dev/) & [shadcn/ui](https://ui.shadcn.com/)（见 [THIRD_PARTY.md](./web/THIRD_PARTY.md)）
- [LinuxDO](https://linux.do) 感谢Linuxdo提供宣传平台

本项目基于 **[MIT License](./LICENSE)** 开源（`Copyright (c) 2026 znc15`）。完整版本历史见 [CHANGELOG.md](./CHANGELOG.md)。
