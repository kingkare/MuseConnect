# MuseConnect 项目接续

## 2026-12-13 v0.9.1 默认网页登录

- 用户要求在网页点登录，完成官网验证即自动识别，无需专用启动脚本或手动复制 Cookie。当前源码中「账号管理 → 登录 Muse」和续登直接开窗；添加账号可先填备注。确认绑定或更新后保存并请求额度，取消、超时和身份冲突保留原账号。手动导入仅作备选。
- 普通安装包含 Selenium。桌面自动选择 Chrome 或 Edge，在本机回环地址打开控制台即可。默认 Compose 启动隔离的 Chromium，在控制台内显示官网；需自设管理员令牌，使用 localhost 或 HTTPS。原 `docker-compose.browser.yml` 只用于兼容独立桌面。单独运行网关镜像没有浏览器服务。
- `web/browser_login.py` 在用户发起的临时窗口内自动检测登录，保留旧版显式核对接口；`web/login_display.py` 和 `components/console/login-screen.tsx` 通过同源 WebSocket 显示一次登录窗口。授权由管理员 API 签发，短时单次使用，结束登录立即断开；浏览器容器没有对外映射端口和账号数据卷。
- Python 3.11.16 全量 1,126 项通过，Ruff、TypeScript、Vite 通过。Windows 下隔离测试由控制台单击打开 Chrome 的 Muse 官网登录页，未登录时保持等待，取消后关闭。模拟身份与显示服务实测识别、取消、绑定、额度、重连、错误身份拦截、续登及窄屏显示。Compose 规范和本机远程 WebDriver 会话通过；当前无 Docker，实际容器和本人真实账号登录仍待验证。
- [v0.9.1 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.9.1) / [与 v0.9.0 对比](https://github.com/znc15/MuseConnect/compare/v0.9.0...v0.9.1)。沿用源码发布；升级先备份 `.env` 和完整数据目录。桌面版需更新依赖并重建前端；Docker 使用新版默认 Compose 配置执行 `docker compose up -d --build`。

## 2026-12-13 v0.9.0 浏览器登录与多账号分配

- 基于 v0.8.0。网页登录、核对身份、确认绑定和进入对话已打通，保留手动导入。「切换」只改变标签页；「账号管理 → 账号分配」设置全局服务账号、六个 IM 渠道和各 API Key 的归属。初始账号 ID 为 `default`，固定选它和跟随服务账号是两个独立选项。保存后立即生效，原账号文件保持原位。
- v0.9.0 发布包原先需单独启用浏览器和点击核对。当前方式见顶部「默认网页登录」。`web/login_window.py` 使用独立临时浏览器，登录票据有效期 5 分钟。`web/accounts.py` 确认前使用临时连接，提交时复核 VM 身份；凭证不返回控制台。前端入口 `pages/cookie.tsx` 和 `components/console/browser-login.tsx`。
- `web/routing.py`、`web/accounts.py` 与 `components/console/account-routing.tsx` 管理分配、校验和持久化。管理员 API 为 `GET/PUT /api/account-routing`，修订号防止旧窗口覆盖。API 密钥按已认证身份分流，改序保留、移除解绑；每个账号独立管理 API 文件和会话。IM 消息、回复、审批和推送按渠道归属投递，远程 ACP 新线程随服务账号，已有线程固定到原账号。独立本机 ACP 沿用本机凭证。
- 各账号独立保存 YOLO，开启后即使关闭控制台也继续自动审批。登录失效时通知可直达原账号更新登录，分配不自动回退。账号管理可见时依次同步各账号额度，总览只同步当前账号，约 5 分钟一次，保留最近 96 次成功结果。前端主题使用 Radix Colors，拉取后先在 `web/` 运行 `npm ci`。
- 发布检查时复现 Python 3.11 同时唤醒与停止监听器导致设置保存挂起。`muse/watcher.py` 改用同任务的 `asyncio.timeout`，新增并发回归测试。Windows 插话测试等待时钟实际前进，保留原有严格期限断言。
- Python 3.11.16 隔离环境全量 pytest 1,118 项通过，Python 3.14.7 相关回归 20 项通过。Ruff、TypeScript 和 Vite 通过。隔离 Mock + Chromium 覆盖模拟登录、切换、保存及取消分配、冲突重载、YOLO 自动批准、额度历史、提醒重登和 320/375px 页面。SDK 替身覆盖重启、失效、同身份续登和账号隔离。Windows 启动器在隔离 Mock 下运行过，独立 Chrome 打开真实 Muse 官网登录页后取消。
- [v0.9.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.9.0) / [与 v0.8.0 对比](https://github.com/znc15/MuseConnect/compare/v0.8.0...v0.9.0)。沿用源码发布；README 已更新实机模拟截图、各启动方式和升级备份说明。升级保留 `.env` 和完整数据目录，Docker 用户重新构建。
- 待验收：本人完成真实 Muse 登录，核对关闭窗口后的消息、推送、审批和额度；真实 IM 渠道联调。当前环境无 Docker，已校验 Compose 规范并通过本地 WebDriver 远程会话测试，容器桌面联调待有 Docker 的主机。

## 2026-12-13 · v0.8.0 · YOLO 全自动审批与排障日志

- 基于 v0.7.2（`dc6565d`）。用户明确要求 YOLO 全部放行。服务账号开启后，已有和后续待审批项均自动处理，优先本次允许，提交失败或超时不再推送人工卡片。仅在重新读取列表、核对详情和修订号后重试；拒绝、过期和未确认分别记录。附加账号保持人工审批。
- 原「Muse 读取审批超时」来自 `egress.approvals` 的 5 秒读取，发生在取得审批 ID 之前。`muse/approvals.py`、`muse/watcher.py` 与 `core/router.py` 分账号合并并发读取、单独退避并记录恢复，状态页使用监听快照；YOLO 的「审批管理」页只看自动处理事件。真实现场的超时诱因仍需对应时段的日志。
- 「实时日志」按账号筛选、暂停和导出最近 1,000 条中的全部匹配事件。`GET /api/activities/export` 为全量窗口，`POST` 指定事件 ID；管理员鉴权、账号隔离，已滚动的选择返回 409。`web/diagnostics.py` 生成白名单 JSON，移除自由文本和凭证，使用文件内会话及审批代号。已保存的附加账号支持离线读取历史。
- [v0.8.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.8.0) · [对比 v0.7.2](https://github.com/znc15/MuseConnect/compare/v0.7.2...v0.8.0)。沿用源码发布，Docker Compose 更新后需重新构建。仓库未配置 GitHub Actions。
- 发布版本全量测试 1,101 项通过，Ruff、TypeScript 和 Vite 构建通过。隔离 Mock + Chromium 验证连续超时 3 次后自动批准、页面零次请求人工审批列表、开关切换、暂停恢复、桌面与 320/375px 界面、实际下载 121 条和筛选导出。SDK 模拟接口覆盖 401/404/503、提交超时、拒绝与过期。真实 Muse、IM 账号联调待现场验证。

## 2026-12-12 · Telegram 链接卡片丢失（GitHub #4）

- [Issue #4](https://github.com/znc15/MuseConnect/issues/4) 上报于 v0.6.1，本地 v0.7.0 也复现了只收到正文、纯卡片超时。原逻辑清空了所有 `delta.presentation` 的文本。
- `muse/gateway.py` 在即时回复、历史和轮询中从助手 `external_link` 的 `payload.data.url` 读取有效 HTTP(S) 地址；纯链接用文本等待时间，保留仅含占位符的父消息 ID。`core/formatter.py` 单独处理整行 URL，防止 Markdown 改写路径。`core/router.py` 和 `muse/followups.py` 复用 #3 的关联与去重逻辑，Telegram 仅对延迟链接定向回传，其他推送沿用原策略。
- 新增 `tests/test_telegram_links.py`。9 项专项与 256 项相关回归通过，Ruff 通过。用 muse-cli 0.3.25 的 `demo-books` 原始事件核对历史、轮询及 Telegram 模拟 HTTP 请求。本地已修复，真实账号联调与发布尚未执行。

## 2026-12-12 · 多账号登录与额度预览

- 「账号管理」复用 `/cookie`。服务账号沿用原 Cookie 和 `POST /api/cookie`，IM、主动推送、ACP、`/v1` 固定走服务账号。附加 Muse 账号先验证 VM，再加密保存。当前选择按浏览器标签页保存在 `sessionStorage`，切换会重建控制台，草稿及文件按账号和会话保留在内存。
- `web/accounts.py` 管理 `/api/accounts`、独立网关、路由、监听和数据目录。控制台请求使用 `X-Muse-Account`，SSE 和媒体用 `?account=`。附加账号凭证密文存主库 KV；迁移保留整个数据目录，含 `muse-cli/profiles.key` 和 `profiles/`。移除登录保留本地历史文件。
- `muse/quota.py` 通过 Muse 登录检查及订阅接口读取周额度、重置时间与额外词元。控制台入口为 `web/src/components/console/accounts.tsx`、`pages/cookie.tsx`、`pages/overview.tsx`。当前账号在总览和账号管理约 5 分钟自动刷新，失败保留上次成功值和时间。
- 本地静态资源已构建。Ruff、TypeScript 和 278 项相关测试通过。Chromium 验证多窗口、切换失败、聊天及草稿附件隔离、更新登录和移除保护；用本地 HTTP 订阅数据验证 0 值、缺失和 429 缓存，检查桌面与 320/375px 窄屏。真实 Muse 账号和线上订阅数据待联调，未发布。

## 2026-12-12 · 钉钉延迟结果丢失（GitHub #3）

- 本地基线为 v0.7.0（`b9e2090`）。[Issue #3 的最新复现](https://github.com/znc15/MuseConnect/issues/3#issuecomment-7584462901)中两条回复相隔 38 秒。此前第一条返回后，后续结果走主动推送，受旧推送配置、子对话首次快照和共享主对话广播影响。
- `muse/followups.py`、`muse/gateway.py` 记录本轮提问、插话与回复 ID，在首轮返回后按 `MUSE_REPLY_TIMEOUT_SEC`（默认 240 秒）关联延迟消息；新用户消息截断无引用的隐式关联。记录仅在当前进程内，切换 Muse VM 清空。已识别且等待重连的回复保留原目标直至消费。
- `muse/watcher.py` 与 `core/router.py` 复用轮询、按序号去重、重新核对绑定和权限，后续结果仅发回原钉钉聊天。无需订阅推送或启用 YOLO。钉钉会话过期码 `300001` 切换机器人 OpenAPI；发送结果未知则记错误并继续后续消息。
- 新增 `tests/test_dingtalk_followups.py`，含私聊、群聊、多人隔离、断流恢复、文件下载及引用、插话等回归。Ruff 和 236 项相关测试通过。隔离回放用实际 SDK 历史解析、路由、轮询与钉钉适配器，模拟上游及 HTTP：1.57 秒发出首条，第 38 秒注入结果与 PDF，第 40.29 秒两者抵达，下一轮无重复。真实企业钉钉与 Muse 账号联调、发布尚未执行。

## 2026-12-12 · 会话管理、消息操作与设置保护

- 对话台可按名称筛选，在侧边对话右上角「…」重命名、置顶、归档。归档后可查历史，恢复后继续，草稿及附件按会话保留在当前页面内存。对话列表与信息查询通过 `session` 实时事件跨窗口更新。
- `GET /api/chats?include_archived=true` 含已归档对话，默认及 IM 仍只列活动会话。`POST /api/chats/action` 通过 Muse SDK 的 `session_op` 执行并回读。保护主对话与 IM、ACP、API 占用的会话；归档后拒绝旧窗口发送和旧 IM 序号切换。重命名同步 IM 绑定，修复 Markdown 导致文件名与会话名丢字。
- 消息支持复制、引用和带原附件手动重试。SDK 未提供独立聊天重生成操作；确认后在原会话追加改写请求，保留旧回答与草稿。前端入口为 `pages/chat.tsx`、`components/console/session-actions.tsx`。
- 系统设置「查看修改」与实际提交共用 `lib/settings-fields.ts` 的字段可见性和差异计算，支持逐项及全部撤销；预览隐藏密钥、连接地址、账号和自定义请求内容。离开设置、前进后退、刷新和退出登录有未保存确认。
- 本地静态资源已更新。Ruff、TypeScript、Vite 和 `test_muse/test_info/test_web/test_router` 共 179 项测试通过。隔离 Mock 网关 + Chromium 验证双窗口同步、断流后归档拦截、草稿与附件恢复、设置热保存及误退出保护，覆盖桌面和窄屏。真实 Muse 账号、外部 IM 联调和发布待后续授权。

## 2026-12-12 · 历史搜索与对话翻页

- 从对话台的搜索按钮或「信息查询 → 历史搜索」进入。搜索支持全部对话或指定侧边对话，首批 15 条，分批显示最多 50 条。结果可打开原文抽屉，按会话与序号核对命中项、查看相邻消息、复制完整文本或进入对应会话。返回时恢复关键词、范围和显示条数。
- 对话台每次加载 50 条，更早消息按最早序号前插并保持阅读位置。浏览时可在输入区回到最新。切换会话取消旧翻页请求；选中的会话已移除时禁用发送，提供返回主对话入口。
- 入口：`web/src/pages/info.tsx`、`web/src/pages/chat.tsx`、`web/src/app.tsx`。后端 `GET /api/chats/messages` 增加可选正整数 `before_seq`（严格小于，升序返回）；`muse/gateway.py` 与 `muse/mock.py` 实现 `get_history_before`。查询历史时空会话代表主对话；搜索时空会话代表全部对话。
- 隔离 Mock 下用 Chromium 验证 105 条消息翻页、实时更新、切换时取消、重试、草稿隔离、长文本和移动端。使用新版需同时加载后端和前端。

## 2026-12-12 · 控制台界面与交互修复

- Python / FastAPI 服务，React 19 + Vite + Tailwind 的控制台位于 `web/`。在 `web/` 执行 `npx tsc --noEmit` 和 `npm run build`；服务从 `src/muse_connect/web/static/` 提供构建结果，该目录由 Git 忽略。
- 已确认界面要求：圆角统一 12px，下拉触发器与展开列表均使用主题样式。共用 `web/src/index.css` 的 `--radius-xl`，Tailwind 用 `rounded-xl`；CSS、动效和裁剪沿用同一变量。分组内部拼接边保持直角。
- 下拉入口：`web/src/components/console/select.tsx` 复用 Radix Select，样式在 `web/src/styles/console.css`。系统设置、主动推送、ACP 接入、信息查询的会话文件均使用该组件。会话选项复用 `sessionKey`；主对话向接口传递原有的空会话语义。
- 回归要点：切换 TTS 或 IM 连接方式时，保存前可切回编辑草稿；隐藏字段不参与待保存状态和提交。文件上传期间切换会话，完成后刷新当前会话。审批请求失败保留手动重试，鉴权恢复时重试一次。
- 本地已构建。隔离 Mock 网关下用 Chromium 操作下拉、核对保存与回读、上传并切换会话、模拟审批请求失败与恢复；检查 12 个页面的桌面与窄屏布局，覆盖浅色与深色主题。TypeScript 检查和 6 项相关接口测试通过。真实 IM 与外部提供方未参与本次测试，未发布。
