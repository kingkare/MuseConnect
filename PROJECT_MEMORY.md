# MuseConnect 项目接续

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

- 项目基线：0.6.1，Python / FastAPI 服务，React 19 + Vite + Tailwind 的控制台位于 `web/`。在 `web/` 执行 `npx tsc --noEmit` 和 `npm run build`；服务从 `src/muse_connect/web/static/` 提供构建结果，该目录由 Git 忽略。
- 已确认界面要求：圆角统一 12px，下拉触发器与展开列表均使用主题样式。共用 `web/src/index.css` 的 `--radius-xl`，Tailwind 用 `rounded-xl`；CSS、动效和裁剪沿用同一变量。分组内部拼接边保持直角。
- 下拉入口：`web/src/components/console/select.tsx` 复用 Radix Select，样式在 `web/src/styles/console.css`。系统设置、主动推送、ACP 接入、信息查询的会话文件均使用该组件。会话选项复用 `sessionKey`；主对话向接口传递原有的空会话语义。
- 回归要点：切换 TTS 或 IM 连接方式时，保存前可切回编辑草稿；隐藏字段不参与待保存状态和提交。文件上传期间切换会话，完成后刷新当前会话。审批请求失败保留手动重试，鉴权恢复时重试一次。
- 本地已构建。隔离 Mock 网关下用 Chromium 操作下拉、核对保存与回读、上传并切换会话、模拟审批请求失败与恢复；检查 12 个页面的桌面与窄屏布局，覆盖浅色与深色主题。TypeScript 检查和 6 项相关接口测试通过。真实 IM 与外部提供方未参与本次测试，未发布。
