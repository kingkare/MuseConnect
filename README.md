<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect：在浏览器登录 Muse，为聊天平台和 API 客户端分配账号">
</p>

<p align="center">
  <a href="https://github.com/znc15/MuseConnect/releases/tag/v0.9.1"><img src="https://img.shields.io/badge/Release-v0.9.1-17645b.svg?style=flat-square" alt="Release v0.9.1"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Compose-0f4c45.svg?style=flat-square" alt="Docker Compose">
  <a href="https://beui.dev/"><img src="https://img.shields.io/badge/WebUI-beUI-14534b.svg?style=flat-square" alt="WebUI: beUI"></a>
</p>

<p align="center">
  <a href="#快速启动">快速启动</a> &emsp;
  <a href="#浏览器登录">浏览器登录</a> &emsp;
  <a href="#同时使用多个-muse-账号">多账号分配</a> &emsp;
  <a href="./docs/API.md">API 文档</a> &emsp;
  <a href="#升级已有实例">升级指南</a> &emsp;
  <a href="#进阶接入与命令">接入与命令</a>
</p>

**MuseConnect** 是个人自托管的 [Muse](https://muse.ai/) 网关。你可以在浏览器里登录多个账号，分别管理工作和个人对话，再从 QQ、Telegram、飞书、钉钉、Discord、API 客户端或 IDE 继续聊天。

**v0.9.1 默认开启网页登录。** 在「账号管理」点「登录 Muse」，完成官网验证后，控制台会自动显示账号和 ID。确认绑定后即可查看额度、开始对话，或[为聊天平台和 API Key 分配账号](#同时使用多个-muse-账号)。

## 界面一览

![账号管理：当前标签页使用工作账号，默认服务账号为个人。可按账号查看周额度历史和控制 YOLO。](./assets/readme/console-accounts.png)

界面示例使用模拟账号与额度。[查看手机端分配界面](./assets/readme/console-mobile.png)

<details>
<summary><b>查看登录确认和账号分配界面</b></summary>

| 核对 Muse 身份后绑定 | 为 IM 渠道和 API Key 指定账号 |
| :---: | :---: |
| [![核对登录身份](./assets/readme/console-login.png)](./assets/readme/console-login.png) | [![选择默认服务账号、渠道和密钥](./assets/readme/console-assign.png)](./assets/readme/console-assign.png) |

</details>

## 快速启动

首次安装请[下载 v0.9.1 源码 ZIP](https://github.com/znc15/MuseConnect/archive/refs/tags/v0.9.1.zip) 并解压，或用 Git 获取对应版本：

```bash
git clone --branch v0.9.1 https://github.com/znc15/MuseConnect.git
cd MuseConnect
```

按使用环境启动：[Windows 本机](#windows-本机) / [Docker Compose](#docker-compose) / [其他桌面系统](#其他桌面系统)。已部署旧版的用户请先[升级已有实例](#升级已有实例)。

### 浏览器登录

1. 在[账号管理](http://127.0.0.1:8080/cookie)点 **登录 Muse**。要添加其他账号，点「添加账号」，可选填备注，再点「登录 Muse」。
2. 在打开的 `https://muse.ai/` 完成登录和验证。桌面版使用本机独立窗口，Docker Compose 直接在控制台内显示登录页。
3. 登录窗口会自动关闭，控制台显示识别到的账号和 ID。核对后点 **确认绑定**，即可查看额度并进入对话。续登时从账号菜单选择「更新登录」，核对后点 **确认更新**。

登录和确认共用 5 分钟。确认前可以随时取消，超时或身份不符时原账号保持不变。临时窗口与日常浏览器配置隔离。只有本次登录的会话会交给服务端验证，控制台只显示身份信息。后续对话通过 `muse-cli` 连接 Muse。

### Windows 本机

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)、[Node.js](https://nodejs.org/)（建议 22.12 或更高版本）和 Chrome 或 Edge。在项目根目录运行：

```powershell
cd web
npm ci
npm run build
cd ..
uv run --locked muse-connect run --host 127.0.0.1
```

打开 [账号管理](http://127.0.0.1:8080/cookie)。普通启动会自动选择浏览器，优先使用 Chrome。以后启动只需最后一行命令，也可以双击 [Windows 启动器](./start-browser.cmd)。

### Docker Compose

首次部署时，在项目根目录复制配置模板：

```bash
cp .env.example .env
```

将 `.env` 中的 `ADMIN_TOKEN` 示例值替换为强随机令牌，再启动服务。使用真实账号时保持 `MUSE_CONNECT_MOCK=false`。

```bash
mkdir -p data
docker compose up -d --build
```

打开 [账号管理](http://127.0.0.1:8080/cookie)，输入管理员令牌，点 **登录 Muse**。默认配置同时启动网关和隔离的 Chromium，登录窗口通过控制台的同源 WebSocket 连接。浏览器容器没有主机端口和数据卷。

> Linux 上若数据卷无法写入，请为容器用户准备可写目录：`sudo install -d -o 10001 -g 10001 -m 0700 data`。

### Docker 登录桌面

登录页运行在部署 MuseConnect 的主机上，请只在自己信任的服务器上登录。远程访问使用 HTTPS，反向代理须保留原始 Host，正确传递 HTTPS 协议并支持 `/api/browser-login/screen` 的 WebSocket 升级。也可以仅转发控制台端口：

```bash
ssh -N -L 8080:127.0.0.1:8080 user@host
```

保持 SSH 连接，在本机打开 [账号管理](http://127.0.0.1:8080/cookie)。限制服务器 8080 端口的访问来源，保持浏览器的控制和屏幕端口仅在容器网络内可用。

<details>
<summary>沿用 v0.9.0 的独立登录桌面</summary>

仅在需要旧版独立桌面时使用以下 Bash 命令。本模式额外映射 `127.0.0.1:7900`，点击「打开登录桌面」后输入单独设置的桌面密码。切回页内登录时直接使用上方的标准 Compose 命令。

```bash
read -rsp "登录桌面密码: " MUSE_BROWSER_PASSWORD && echo
export MUSE_BROWSER_PASSWORD
docker compose -f docker-compose.yml -f docker-compose.browser.yml up -d --build
```

</details>

### 其他桌面系统

在有图形桌面的 macOS 或 Linux 上安装 uv、Node.js 和 Chrome 或 Edge，在项目根目录执行：

```bash
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --host 127.0.0.1
```

<details>
<summary>登录窗口没有打开怎么办？</summary>

- 桌面版请在运行 MuseConnect 的电脑上打开 `http://127.0.0.1:8080/cookie` 或使用 `localhost`。首次启动浏览器时，Selenium Manager 会获取匹配的驱动。可通过进程环境变量 `MUSE_BROWSER_LOGIN=chrome` 或 `edge` 指定浏览器，`off` 关闭网页登录。
- 使用 HTTP 或 HTTPS 代理时，驱动下载遵循 Muse 代理设置。使用 SOCKS 代理时请先将对应的 ChromeDriver 或 Edge WebDriver 加入 `PATH`。网页登录需要免密代理。
- 无图形桌面的服务器请使用项目的默认 Compose 配置。若连接断开，点「重新连接」。单独运行网关镜像时没有浏览器服务，原有「手动导入」仍可用。

</details>

## 同时使用多个 Muse 账号

先在「账号管理」添加第二个账号。建议给账号设置易区分的备注，例如「个人」和「工作」。

| 想做什么 | 操作 | 影响范围 |
| :--- | :--- | :--- |
| 临时切到其他账号聊天 | 右上角选账号，或点账号卡片的「切换」 | 当前标签页。刷新保留选择，切回时恢复页内草稿和附件 |
| 改变默认服务账号 | **账号管理 → 账号分配 → 服务账号** | 跟随服务账号的渠道、API Key 和新建的远程 ACP 线程 |
| 固定某个聊天平台 | 在「IM 渠道」为对应平台选账号 | 该渠道的消息、审批通知和主动推送 |
| 给不同客户端分配账号 | 在「API 密钥」为每个 Key 选账号 | 该密钥的对话、会话与文件。密钥按配置顺序编号，调换顺序保留原绑定 |

点 **保存分配** 后，新请求立即使用新配置。想恢复默认分配时，选择「跟随服务账号」。已有远程 ACP 线程继续使用创建时的账号，本机独立 ACP 命令沿用本机登录。详见 [API 账号分配](./docs/API.md#按密钥选择账号)。

### 查看登录状态与额度

- **在线** 表示网关已连接并通过认证；**已保存** 表示本机保留登录，当前尚无连接状态。登录失效时，点通知或账号卡片上的「重新登录」，核对原身份后即可更新。失效期间请求不会自动转给其他账号。
- **额度历史** 保留最近 96 次成功同步的读数，显示剩余比例、用量和额外词元。时间使用浏览器本地时区。读取失败时仍可查看上次读数。
- 页面可见时，「总览」约每 5 分钟刷新当前账号，「账号管理」依次刷新各个已登录账号。也可以点「刷新全部额度」。关闭页面后暂停额度采样，后台消息和已启用的 YOLO 继续运行。

**移除账号**：先解除分配并结束对应的远程 ACP 线程。在使用该账号的标签页切换账号或关闭页面，再从账号卡片的「…」选择「移除账号」。本机登录会被清除，Muse 云端对话和本机历史文件保留。

## 升级已有实例

1. 等待正在执行的长任务结束，正常停止旧实例。**备份 `.env` 和完整的 `data/` 目录**。如果使用自定义数据目录，备份 `MUSE_CONNECT_DATA_DIR` 指向的位置，包含数据库、`muse-cli/`（含 `profiles.key`）和 `profiles/`。
2. 下载并解压 [v0.9.1 源码](https://github.com/znc15/MuseConnect/archive/refs/tags/v0.9.1.zip)，沿用原配置和数据目录。Git 用户可在工作区无未提交改动时执行 `git fetch origin --tags`，再执行 `git switch --detach v0.9.1`。
3. 本机按[快速启动](#快速启动)重新安装前端依赖、构建并启动服务。Docker 执行 `docker compose up -d --build`，原先使用独立登录桌面的实例也可用这条命令切换为页内登录。
4. 打开[健康检查](http://127.0.0.1:8080/healthz)，确认 `version` 为 `0.9.1`。刷新控制台，核对服务账号、渠道分配和 YOLO 状态。点「添加账号」应默认选中「网页登录」。

从 v0.8.0 升级后，原服务账号仍是默认服务账号，保留原有 YOLO 设置。附加账号可分别开启 YOLO。需要回退时，停止新实例，恢复旧版源码和升级前的整套备份。

## 核心能力

| 模块 | 能力 |
| :--- | :--- |
| **IM 渠道** | QQ OneBot v11、官方 QQ Bot、Telegram、飞书 / Lark、钉钉、Discord。支持渠道白名单、会话绑定与主动推送。[接入与命令](#进阶接入与命令) |
| **兼容 API** | 支持 OpenAI Chat Completions、Responses、Anthropic Messages、文件和会话接口，可接入 Claude Code、Codex CLI 和 Cherry Studio。[接口示例](./docs/API.md) |
| **多媒体** | 收发图片和文件，支持 OpenAI 兼容 STT、Edge、Cartesia、OpenAI 兼容 TTS、ElevenLabs 和自定义 HTTP 模板，可在控制台试听。 |
| **对话审批** | 对话中途插话、引用消息、搜索历史、按账号自动审批及导出脱敏日志。 |
| **服务管理** | 在 beUI 控制台热更新配置，管理代理、主动推送及 ACP v1 IDE 桥接。开启 `PROXY_ONLY` 后，缺少所需代理的请求会被拦截。 |

<details>
<summary><b>查看系统架构与其他控制台页面</b></summary>

![MuseConnect 架构：按渠道和密钥分配账号，独立管理审批和会话，通过代理策略访问 Muse 与语音服务。](./assets/readme/architecture.svg)

[总览](./assets/readme/console-overview.png) / [系统设置](./assets/readme/console-settings.png) / [主动推送](./assets/readme/console-push.png) / [ACP 接入](./assets/readme/console-acp.png) / [关于与更新](./assets/readme/console-about.png)

</details>

## 控制台使用指南

### 管理对话和消息

在**对话台**左侧按名称筛选，手机上先点「切换对话」。选中侧边对话后，点右上角「…」可重命名、置顶或归档。归档后仍可查看和复制历史消息；选中「已归档」中的对话，点「恢复对话」即可继续聊天。

将鼠标移到消息上可复制原文或引用到输入框，触屏上操作按钮直接显示。点最新回答旁的「重新生成」并确认，会在同一对话追加一条改写请求，保留原回答。发送失败可带原附件「重新发送」，或点「取回草稿」再编辑。

### 查找旧消息并继续对话

在**对话台**右上角点击搜索图标，或进入**信息查询 → 历史搜索**。从侧边对话打开时默认搜索该对话，也可切换到「全部对话」。输入关键词后，点「查看原文」阅读命中消息和前后文，点「复制原文」复制这条消息的完整文本。搜索结果可分批展开，最多显示 50 条。

点「进入对话」回到对应会话继续聊天。对话台默认显示最近 50 条消息，向上滚动后可「加载更早消息」，在输入区点「回到最新」返回末尾。

### YOLO 自动审批

在 **账号管理** 找到目标账号，点「开启 YOLO」，也可在 **审批管理** 切换当前账号的模式。IM 管理员发送 `/yolo on`、`/yolo off` 或 `/yolo status` 管理本渠道对应的账号。每个账号单独保存开关。开启后，已有和后续待审批请求都会自动选择允许，优先「允许一次」，关闭控制台后仍继续处理。关闭 YOLO 恢复人工处理。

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
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --mock --host 127.0.0.1 --port 8080
# 可选：在另一个终端执行 cd web && npm run dev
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
- **Discord**：填入 `DISCORD_BOT_TOKEN`，支持 DM/频道 `@`、附件与代理（支持 SOCKS5 或 HTTP 代理）。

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

在任意已接入 IM 的私聊、群聊或 Telegram/飞书话题发送 **`/push here`** 即可一键订阅 Muse 主动消息；也可在控制台 **主动推送（`/push`）** 页面开关 6 平台渠道、切换 `all_unhandled` / `proactive_only` 或直接主动下发通知。仅向已启用且在线的渠道发送。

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
MUSE_YOLO_MODE=false                           # 初始账号的 YOLO 默认值
```

</details>

<details>
<summary><b>IM 斜杠命令速查</b></summary>

| 分类 | 命令 | 说明 |
| :--- | :--- | :--- |
| **会话** | `/help`、`/new [标题]`、`/voice [auto\|on\|off]`、`/pick <序号>` | 帮助、新建独立侧边对话、切换语音模式、选择 Muse 快捷选项 |
| **切换（管理员私聊）** | `/main`、`/chats`、`/thread <序号或ID>` | 主对话与历史侧边对话切换（Telegram 带快捷按钮） |
| **信息查询** | `/info [session\|files\|muse\|tasks\|goals\|mail\|connectors\|activity\|search 词]` | 会话/文件（通用）与账号/任务/目标/邮件/动态（管理员私聊） |
| **主动推送（管理员）** | `/push [status\|on\|off\|here\|unbind\|mode all\|proactive\|test]` | 查看/启停转发、订阅当前聊天或话题、发送测试推送 |
| **运维与审批（管理员）** | `/status`、`/proxy [only on\|off]`、`/sync`、`/approve <ID> <yes\|no>`、`/yolo [on\|off\|status]` | 运行状态、远程代理切换、同步 Telegram 菜单、人工审批与 YOLO 自动审批开关 |

</details>

---

## 安全提示

> [!WARNING]
> **非官方客户端**：MuseConnect 通过 [`muse-cli`](https://github.com/nikships/muse-cli) 访问 `muse.ai` 非官方协议，仅限**个人自托管**，勿用于批量抓取或转售。暴露公网时务必使用高强度 `ADMIN_TOKEN` 与 HTTPS/WSS，并关闭 `/api/events` 反代缓冲。

## 致谢与开源协议

- [nikships/muse-cli](https://github.com/nikships/muse-cli)（Noise-XX 协议层）
- [ana52070/museai-acp](https://github.com/ana52070/museai-acp)（ACP 架构参考）
- [beUI](https://beui.dev/)、[shadcn/ui](https://ui.shadcn.com/)、[Radix Colors](https://www.radix-ui.com/colors) 和 [noVNC](https://novnc.com/)（见 [THIRD_PARTY.md](./web/THIRD_PARTY.md)）
- 感谢 [Linux DO](https://linux.do) 提供宣传平台。

## 相关交流平台
- [QQ群](https://qm.qq.com/q/DEZWZwhsZM)

本项目基于 **[MIT License](./LICENSE)** 开源（`Copyright (c) 2026 znc15`）。完整版本历史见 [CHANGELOG.md](./CHANGELOG.md)。
