# 将 MuseConnect 接入 LLM 客户端

先在控制台「账号管理」中登录 Muse。默认情况下，`/v1` 使用服务账号。控制台右上角的切换仅对当前标签页生效。

为客户端设置一条 `API_KEYS` 密钥。可以用逗号、空格或换行分隔多条密钥；`ADMIN_TOKEN` 也可调用 `/v1`。两者都未配置时，只允许本机回环地址访问。远程访问时使用 HTTPS。

下文以 `http://127.0.0.1:8080` 为例，`MUSE_API_KEY` 为你在客户端终端设置的密钥环境变量。

## 按密钥选择账号

在「账号管理 → 账号分配」中为 API Key 选择账号。编号对应 `API_KEYS` 的配置位置，重复密钥按第一次出现的位置显示。保存后密钥与账号绑定，重新排序保留绑定。移除密钥会解除分配。使用 `ADMIN_TOKEN` 的请求、未指定账号的密钥以及无密钥的本机访问均跟随服务账号。

授权后的聊天、会话和文件请求按密钥分流，客户端传入的 `X-Muse-Account` 不参与选择。改绑后原账号的会话和文件仍在原账号下；如需继续使用，可将原密钥分配回原账号。登录失效时，从控制台为对应账号更新登录。

管理员可用 `GET /api/account-routing` 读取当前分配，再向 `PUT /api/account-routing` 提交变更。保留读取结果的 `revision`，密钥使用返回的临时 `keys[].id`，目标账号 ID 来自 `GET /api/accounts`。例：

```json
{
  "revision": "<revision>",
  "service": "<账号 ID>",
  "channels": { "telegram": "default" },
  "keys": { "<keys[].id>": null }
}
```

`default` 指初始账号，`null` 解除该渠道或密钥的独立分配，省略的字段保留原值。若分配或密钥已变化，服务返回 409，重新读取后再提交。密钥条目只返回配置位置、临时 ID 和绑定的账号 ID。

## Claude Code

将 `ANTHROPIC_BASE_URL` 指向服务地址，末尾省略 `/v1`。后台小模型请求使用临时旁支。

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_AUTH_TOKEN="$MUSE_API_KEY"
export ANTHROPIC_MODEL=muse-side
export ANTHROPIC_DEFAULT_HAIKU_MODEL=muse-ephemeral
claude
```

PowerShell 用 `$env:ANTHROPIC_BASE_URL = 'http://127.0.0.1:8080'` 等写法设置同名变量。也可用 `ANTHROPIC_API_KEY` 发送 `x-api-key`。更多设置见 [Claude Code 网关接入指南](https://code.claude.com/docs/en/llm-gateway-connect)。

## OpenAI SDK 与 Cherry Studio

OpenAI 兼容客户端的 Base URL 为 `http://127.0.0.1:8080/v1`，模型选 `muse-side`。

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key=os.environ["MUSE_API_KEY"])
reply = client.chat.completions.create(
    model="muse-side",
    messages=[{"role": "user", "content": "用三句话说明你能做什么。"}],
)
print(reply.choices[0].message.content)
```

用 curl 查看一轮流式回复（`-N` 关闭 curl 的输出缓冲）：

```bash
curl -fsSN http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $MUSE_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"muse-side","stream":true,"messages":[{"role":"user","content":"你好"}]}'
```

## Codex CLI（Responses 基础兼容）

在 [Codex 配置文件](https://learn.chatgpt.com/docs/config-file/config-reference)中选用自定义提供方：

```toml
model_provider = "museconnect"
model = "muse-side"

[model_providers.museconnect]
name = "MuseConnect"
base_url = "http://127.0.0.1:8080/v1"
env_key = "MUSE_API_KEY"
wire_api = "responses"
```

Responses 支持文本、函数调用与函数结果。不传 `conversation_id` 时，每轮发送完整 `input` 历史；服务忽略 `previous_response_id`。工具由客户端执行，Responses 仅处理 `function` 工具。OpenAI 与 Anthropic 的常规文本请求也可使用内联 Base64 图片；远程图片 URL 会在输入中标记为已略过。Token 用量为估算值。

## 选择对话模式

| 模型 | 写入位置 |
| --- | --- |
| `muse-side` | 旁支。历史连续时只发送新增内容。不传逻辑 ID 时，编辑或回退历史会重放到新旁支。 |
| `muse-main` | Muse 主对话，与网页版主对话共享历史。 |
| `muse-ephemeral` | 每次创建临时旁支，处理完即回收。 |
| `muse` | `API_DEFAULT_MODE`，默认 `side`。其他模型名也使用它，含 `haiku` 的模型名使用临时旁支。 |

对话请求里的模型名不做白名单校验：写错的名称会按 `API_DEFAULT_MODE` 处理，响应回显客户端发来的原名，控制台活动记录里显示为「自定义模型」。要确认一个名称是否受支持，用 `GET /v1/models/{id}`。

`X-Muse-Mode: side|main|ephemeral` 可覆盖模型的模式。`X-Muse-Session` 可用现有 Muse 旁支建立映射，优先级高于模式选择；清理映射时保留此旁支。

## 用同一个 ID 继续对话

第一轮可省略 `conversation_id`，也可给每场对话选一个 ID。带上该 ID 后，同一把密钥下的请求会复用 Muse 对话，切换模型别名或调整系统提示仍可继续。已匹配的历史只发送新增部分；精简客户端可以只发最新消息。若请求带来的历史和上轮无法匹配，服务会在原对话中发送所提供的历史，Muse 已有的消息仍会保留。

```json
{
  "model": "muse-side",
  "conversation_id": "release-notes:2026-12",
  "messages": [{"role": "user", "content": "继续整理上轮提到的发布步骤。"}]
}
```

Chat Completions、Responses 和 Messages 均支持顶层字段；Anthropic 还接受 `metadata.conversation_id`。请求按顶层字段、Anthropic 元数据、`X-Muse-Conversation` 请求头的顺序选择。ID 长度 1–128，字符范围为 `[A-Za-z0-9_.:@-]`；服务器签发的 ID 为 `conv_<32 位十六进制>`。普通模型别名沿用已绑定模式；用 `X-Muse-Mode` 或明确的模式模型切换到其他模式会返回 `conversation_mode_conflict`。显式 ID 搭配 `ephemeral` 会建立持久旁支。省略 ID 的临时旁支照常回收；之后回传该轮 ID，会从新旁支开始。

成功响应的 JSON 和 `X-Muse-Conversation` 响应头都带 ID。流式请求从响应头或终止帧获取：Chat 的结束块（及可选的 usage 块）、Responses 的 `response.completed.response`、Anthropic 的 `message_stop`。`X-Muse-Session-Id` 是当前 Muse 旁支 ID（主对话为空），`X-Muse-Mode` 是实际模式。

如果映射中的 Muse 旁支已被删除，服务最多重建一次，沿用逻辑 ID，将请求里提供的系统提示、工具和历史发到新旁支。`X-Muse-Rebuilt: 1` 表示本轮替换了已有旁支。精简客户端只发了最新一轮时，`X-Muse-Context-Lost: 1` 表示更早的历史没有随重建恢复。需要完整恢复时，客户端应保留并提交完整的对话记录。

### 创建、查看和删除会话

```bash
curl -fsS http://127.0.0.1:8080/v1/conversations \
  -H "Authorization: Bearer $MUSE_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"conversation_id":"release-notes:2026-12","mode":"side","title":"发布步骤"}'
```

```json
{
  "id": "release-notes:2026-12",
  "object": "conversation",
  "mode": "side",
  "session_id": "muse-side-id",
  "created_at": 1796860800,
  "last_used_at": 1796860800,
  "expires_at": 1797120000,
  "turns": 0
}
```

| 请求 | 返回 |
| --- | --- |
| `POST /v1/conversations` | 创建会话。`conversation_id`、`mode` 和 `title` 均可省略。再次提交有效的同名会话会返回原会话。 |
| `GET /v1/conversations` | `{"object":"list","data":[…],"has_more":false}`，仅列出当前密钥的有效会话。 |
| `GET /v1/conversations/{id}` | 同上例的会话对象。 |
| `DELETE /v1/conversations/{id}` | `{"id":"release-notes:2026-12","object":"conversation","deleted":true}`。同时删除 API 创建且仍归它管理的 Muse 旁支。 |

会话时间使用 Unix 秒；`expires_at: null` 表示保留映射。过了空闲时间，再使用同一逻辑 ID 会开启新对话。关闭 `API_CONVERSATIONS_ENABLED` 后，管理接口和显式 JSON ID 返回 404，原有指纹匹配与请求头提示值仍可使用。

## 上传后用 `file_id` 引用长文本

把长提示词或工具清单保存成文件，避免挤占 JSON 转义空间和命令行长度，也便于在多个请求中复用。用 `curl -F 'file=@notes.md'` 时，命令行只包含路径，文件正文留在请求体内。Muse 最终接收展开后的文本，执行相同的上游风控规则。兼容层的日志和活动记录不写入正文或客户端文件名。

```bash
curl -fsS http://127.0.0.1:8080/v1/files \
  -H "Authorization: Bearer $MUSE_API_KEY" \
  -F 'file=@notes.md' -F 'purpose=user_data'
```

```json
{
  "id": "file-0123456789abcdef01234567",
  "object": "file",
  "bytes": 1260,
  "created_at": 1796860800,
  "expires_at": 1796947200,
  "filename": "notes.md",
  "purpose": "user_data",
  "status": "processed"
}
```

接受 UTF-8 的 `.txt`、`.md`、`.json`；无扩展名时可以用 `text/plain`、`text/markdown`、`application/json` 标明类型。服务去掉开头的 UTF-8 BOM，拒绝 NUL，并解析 JSON 文件。`bytes` 和配额按上传字节计数，包含 BOM。`purpose` 最长 64 字符，默认 `user_data`。过期时间在上传时确定，引用不会续期。

| 请求 | 返回 |
| --- | --- |
| `GET /v1/files` | `{"object":"list","data":[…],"has_more":false}`，仅列出当前密钥的有效文件。 |
| `GET /v1/files/{id}` | 同上例的文件对象。 |
| `GET /v1/files/{id}/content` | UTF-8 文本，`Content-Type: text/plain; charset=utf-8`。 |
| `DELETE /v1/files/{id}` | `{"id":"file-0123456789abcdef01234567","object":"file","deleted":true}`。 |

可以把文件放在消息的 `content` 数组里，按协议选用一个内容块：

- Chat Completions：`{"type":"file","file":{"file_id":"file-0123456789abcdef01234567"}}`
- Responses：`{"type":"input_file","file_id":"file-0123456789abcdef01234567"}`
- Anthropic Messages：`{"type":"document","source":{"type":"file","file_id":"file-0123456789abcdef01234567"}}`

也可以用三套接口共用的 `muse_files`，将不同文件放到对应的位置。各字段均可省略：

```json
{
  "model": "muse-side",
  "messages": [{"role": "user", "content": "按这些资料写发布摘要。"}],
  "muse_files": {
    "system_prompt": "file-00112233445566778899aabb",
    "user_prompt": "file-112233445566778899aabbcc",
    "context": ["file-0123456789abcdef01234567"],
    "tools": "file-2233445566778899aabbccdd"
  }
}
```

`system_prompt` 加在系统提示词开头；`user_prompt` 成为最终用户消息，已有最终用户消息时追加；`context` 依次插在最终消息前。文本文件用 `[File: 文件名]` 和 `[/File]` 标明边界。`tools` 是一个包含当前协议工具定义数组的 JSON 文件；与请求本身的工具合并，同名工具返回 400。

### 只为一轮请求上传

三个生成端点也接受 `multipart/form-data`。`request` 是普通 JSON 请求字符串，可省略；省略时默认模型 `muse`，例如仅提供 `user_prompt`。`context` 可以重复；其余文件字段各传一份：

```bash
curl -fsS -i http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $MUSE_API_KEY" \
  -F 'request={"model":"muse-side","messages":[{"role":"user","content":"生成发布摘要"}]}' \
  -F 'system_prompt=@style.txt' \
  -F 'context=@notes.md' -F 'context=@changes.txt' \
  -F 'user_prompt=@question.txt' -F 'tools=@chat-tools.json' \
  -F 'store=true'
```

默认临时文件在本轮解析后释放，响应不返回文件 ID。使用 `store=true` 时，`X-Muse-File-Ids` 按表单上传顺序返回逗号分隔的 ID，后续可引用。临时和持久上传均计入本次请求的大小检查，连同该密钥已占用的文件空间一起校验配额。JSON 请求或 multipart 中的 `request` 上限为 20 MiB；所有文件展开后仍受 `API_MAX_PROMPT_CHARS` 约束，过大时请拆文件或缩短输入。

## 工具由客户端执行

用 `tool_choice` 选择本轮策略：`auto` 允许工具或文本，`none` 停用工具，`required`（Anthropic 为 `any`）会提示 Muse 调用工具，指定名称时只解析该工具。Chat 和 Responses 设置 `parallel_tool_calls: false` 时最多返回一个调用；Anthropic 在 `tool_choice` 中设置 `disable_parallel_tool_use: true`。默认允许并行。

Muse 以纯文本返回调用，服务再把它翻译成各协议的工具字段，原文形如：

```text
<muse_tool name="weather">{"city":"Tokyo"}</muse_tool>
```

标签须单独成行、放在 Markdown 代码块之外，标签内的 JSON 必须符合该工具的参数 Schema；标签外的文字作为同一回合的正文。

`required` 和指定名称都只是随提示词发给 Muse 的请求，并非接口层面的强制约束：Muse 仍可能只回一句计划或开场白，不产生任何调用。服务会先追加一次「现在直接调用工具」的追问（`API_TOOL_NUDGE`，默认开启）：`required` 或指定名称下，追问后仍无调用返回 502 `tool_call_required`；`auto` 下，回复若只是「我先看看…」「Checking for note.txt…」这类计划式短句，追问后仍无调用同样返回 502 `tool_call_required`，而明确的文本答案照常以 `finish_reason: "stop"` 返回。因此启用追问和熔断时，单个请求最多向 Muse 发送 `1 + API_TOOL_REPAIR_RETRIES + 1` 次（默认 3 次）。

Chat Completions 示例：

```json
{
  "model": "muse-side",
  "messages": [{"role":"user","content":"查询东京的天气。"}],
  "tools": [{"type":"function","function":{"name":"weather","parameters":{
    "type":"object","properties":{"city":{"type":"string"}},"required":["city"]
  }}}],
  "tool_choice": {"type":"function","function":{"name":"weather"}},
  "parallel_tool_calls": false
}
```

Responses 在 `tools` 中将 `name` 和 `parameters` 放在 `type: "function"` 同一层，指定工具用 `{"type":"function","name":"weather"}`。Anthropic 使用 `{"name":"weather","input_schema":{…}}`，指定工具用 `{"type":"tool","name":"weather","disable_parallel_tool_use":true}`。

收到调用时，用它的调用 ID 执行本地工具并回传结果：Chat 回传 `role: "tool"` 和 `tool_call_id`，Responses 回传 `function_call_output` 和 `call_id`，Anthropic 回传 `tool_result` 和 `tool_use_id`。流式客户端按调用位置拼接参数片段，拿到完整 JSON 后再执行。校验支持 Draft 2020-12（默认）与 Draft 7，仅解析本地引用。错误参数先在 Muse 内部尝试修正，失败时返回 `invalid_tool_arguments`。关闭工具功能时，普通请求走文本模式并收到 `X-Muse-Tools: disabled`；指定必调工具的请求返回 400。

同一工具、同一参数的连续重复会消耗整轮等待却拿不到新信息，服务对它在两处设限。工具结果回传时，若该调用已是第 2 次连续出现，结果文本末尾会追加一行 `[熔断]` 提示，要求 Muse 换参数或直接说明阻塞点。新请求进入时，若历史里相同调用的连续次数已达到 `API_TOOL_REPEAT_LIMIT`（默认 3），本轮不再发送，直接返回 409 `tool_loop_detected`，客户端应换参数、修好本地工具环境，或新建会话。设为 0 关闭这两处判定。工具执行失败属于环境问题，服务无法代客户端解决；把错误文本写成可操作的内容（缺什么、怎么装）比让模型原样重试更有效。

## 遇到错误时的处理

OpenAI 接口在 `error` 内返回 `type`、`code`、`message` 和 `muse_action`，字段错误还可能携带 `param`。Anthropic 保留 `{"type":"error","error":{…}}`，在内部错误对象中增加 `muse_action`。已开始流式传输的错误以协议原生的 SSE 错误事件结束。

```json
{
  "error": {
    "type": "rate_limit_error",
    "code": "server_busy",
    "message": "API 并发已满，请稍后重试。",
    "muse_action": "retry"
  }
}
```

| 条件 | HTTP | OpenAI `type` / `code` | `muse_action` |
| --- | ---: | --- | --- |
| 当前密钥达到 60 秒请求上限 | 429 | `rate_limit_error` / `rate_limit_exceeded` | `retry` |
| 执行中的 API 回合达到全局上限 | 429 | `rate_limit_error` / `server_busy` | `retry` |
| 同一会话的上一轮未完成，等待超时 | 409 | `invalid_request_error` / `conversation_busy` | `retry` |
| Muse 限频 | 429 | `rate_limit_error` / `muse_rate_limited` | `retry` |
| Muse 网关失败、服务暂不可用、等待回复超时 | 502 / 503 / 504 | `api_error` / `muse_gateway_error`、`muse_unavailable`、`muse_timeout` | `retry` |
| Muse 会话失效，且本轮重建未恢复 | 502 | `api_error` / `muse_session_not_found` | `new_session` |
| Muse Cookie 失效或未配置，请在控制台更新 | 401 | `authentication_error` / `muse_auth_error` | `manual` |
| 出站代理受限、上游配置不兼容 | 502 | `api_error` / `muse_proxy_error`、`muse_configuration_error` | `manual` |
| 工具定义无效、必调工具已禁用、会话模式冲突 | 400 | `invalid_request_error` / `invalid_tool_schema`、`tools_not_supported`、`conversation_mode_conflict` | `manual` |
| 工具参数修正失败 | 502 | `api_error` / `invalid_tool_arguments` | `retry` |
| 追问一次后仍只回计划、没有调用（`required`、指定工具，或 `auto` 下的计划式短句） | 502 | `api_error` / `tool_call_required` | `retry` |
| 相同工具调用连续重复达到上限 | 409 | `invalid_request_error` / `tool_loop_detected` | `manual` |
| 文件类型、不合规编码或 JSON | 400 | `invalid_request_error` / `unsupported_file_type`、`invalid_file_encoding`、`invalid_json_file` | `manual` |
| 文件过大或超配额 | 413 | `invalid_request_error` / `file_too_large`、`file_quota_exceeded` | `manual` |
| 文件或会话找不到、功能关闭 | 404 | `invalid_request_error` / `file_not_found`、`conversation_not_found`、`api_files_disabled`、`api_conversations_disabled` | `manual` |
| 兼容接口整体关闭 | 404 | `not_found_error` / `api_disabled` | `manual` |
| `GET /v1/models/{id}` 查询不存在的模型 | 404 | `not_found_error` / `model_not_found` | `manual` |
| 对话请求引用已过期的文件 | 400 | `invalid_request_error` / `file_expired` | `manual` |
| 最新用户消息本身超出提示词上限（与文件预算超限的 413 区分） | 400 | `invalid_request_error` / 无 | `manual` |

HTTP 429 带以秒计的 `Retry-After`。服务只对发送前的瞬时故障（例如创建旁支或读取对话列表失败）做带抖动的退避重试。发送结果不确定时，客户端应先确认上轮是否已到达 Muse，再决定是否重发。遇上 `new_session` 时，可换一个 ID 并带上需要恢复的历史。

普通流式请求可在回复完成前开流，每 8 秒发送保活。需要先完成工具参数校验或确认是否重建旁支时，服务等结果确定后发送 HTTP 头，再按协议分段输出。

## 管理与运行设置

模型列表和详情为 `GET /v1/models`、`GET /v1/models/{id}`；Anthropic 估算输入 Token 数使用 `POST /v1/messages/count_tokens`。

管理员用 `ADMIN_TOKEN` 访问 `GET /api/compat/status`，查看会话、文件总数和字节数、全局限频/并发拒绝次数 `rate_limited_total`、发送前重试次数 `retried_total`。删除映射用 `DELETE /api/compat/sessions/{conversation_key}`，取值来自状态列表。`POST /api/compat/cleanup` 返回 `{"ok":true,"removed":2,"files_removed":1}`；默认回收空闲映射、十分钟以上的遗留临时旁支、过期文件和孤立文件。传入 `{"all":true}` 还会清理未占用的持久映射，保留 Muse 主对话和显式指定的旁支。

控制台的「API 接入」按当前标签页选中的账号查看和清理会话。脚本调用上述 `/api/compat/*` 管理接口时，用 `X-Muse-Account: <账号 ID>` 指定账号，省略时管理初始账号。

编辑 [`.env.example`](../.env.example) 中列出的环境变量，或在 `/api/settings` 的 `api` 区段热更新。原有 `enabled`、`keys`、`default_mode`、`tools_enabled`、`max_prompt_chars` 和 `side_idle_hours` 同样支持热更新。提示词超长时优先保留最新用户消息；最新消息单独超限时需拆分。

| 环境变量 | `settings.api` 键 | 默认值 / 范围 | 调整建议 |
| --- | --- | --- | --- |
| `API_ENABLED` | `enabled` | `true` | 关闭后 `/v1` 全部返回 404 `api_disabled`。 |
| `API_TOOLS_ENABLED` | `tools_enabled` | `true` | 关闭后普通请求降级为文本模式并带 `X-Muse-Tools: disabled`。 |
| `API_MAX_PROMPT_CHARS` | `max_prompt_chars` | 200000；4000–2000000 字符 | 展开后的提示词上限，文件与工具定义一并计入。 |
| `API_SIDE_IDLE_HOURS` | `side_idle_hours` | 72；0–8760 小时 | 0 表示映射永不过期。 |
| `API_FILES_ENABLED` | `files_enabled` | `true` | 只需 JSON 文本时可关闭。 |
| `API_FILE_MAX_BYTES` | `file_max_bytes` | 2097152；1024–33554432 字节 | 按常见单文件大小设置。 |
| `API_FILE_TOTAL_BYTES` | `file_total_bytes` | 20971520；1024–536870912 字节/密钥 | 为并用的上下文和工具文件留空间。 |
| `API_FILE_TTL_HOURS` | `file_ttl_hours` | 24；1–720 小时 | 只影响新上传；短任务可缩短保留时间。 |
| `API_CONVERSATIONS_ENABLED` | `conversations_enabled` | `true` | 关闭后沿用原指纹匹配。 |
| `API_LOCK_TIMEOUT_SEC` | `lock_timeout_sec` | 120；1–900 秒 | 单会话通常有长回复时适当增加。 |
| `API_TOOL_VALIDATION` | `tool_validation` | `true` | 保持开启，客户端只会收到通过校验的调用。 |
| `API_TOOL_REPAIR_RETRIES` | `tool_repair_retries` | 1；0–3 次 | 设为 0 则校验失败直接返回错误，减少额外等待。 |
| `API_TOOL_NUDGE` | `tool_nudge` | `true` | 必调工具下无调用时追问一次；关闭后直接返回 `tool_call_required`。 |
| `API_TOOL_REPEAT_LIMIT` | `tool_repeat_limit` | 3；0–20 次 | 相同调用连续重复的拒绝阈值；0 关闭提示与拒绝。 |
| `API_RATE_LIMIT_PER_MIN` | `rate_limit_per_min` | 0；0–6000 次/分钟/密钥 | 0 为关闭；共享入口按正常请求频率设置。 |
| `API_MAX_CONCURRENCY` | `max_concurrency` | 8；1–64 回合 | 上游回复慢时先降低并发。 |
| `API_RETRY_MAX` | `retry_max` | 2；0–5 次 | 设为 0 关闭自动重试，便于直接诊断失败。 |

会话空闲时间沿用 `API_SIDE_IDLE_HOURS`（72 小时，0 表示永不过期）；文件期限单独计时。
