# 将 MuseConnect 接入 LLM 客户端

在控制台更新 Muse Cookie 后，为客户端设置一条 `API_KEYS` 密钥。可以用逗号、空格或换行分隔多条密钥；`ADMIN_TOKEN` 也可调用 `/v1`。两者都未配置时，只允许本机回环地址访问。远程访问时使用 HTTPS。

下文以 `http://127.0.0.1:8080` 为例，`MUSE_API_KEY` 为你在客户端终端设置的密钥环境变量。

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

Responses 支持文本、函数调用与函数结果。每轮发送完整 `input` 历史；服务忽略 `previous_response_id`。工具由客户端执行，Responses 仅处理 `function` 工具。OpenAI 与 Anthropic 的常规文本请求也可使用内联 Base64 图片；远程图片 URL 会在输入中标记为已略过。Token 用量为估算值。

## 选择对话模式

| 模型 | 写入位置 |
| --- | --- |
| `muse-side` | 旁支。历史连续时只发送新增内容；编辑或回退历史会重放到新旁支。 |
| `muse-main` | Muse 主对话，与网页版主对话共享历史。 |
| `muse-ephemeral` | 每次创建临时旁支，处理完即回收。 |
| `muse` | `API_DEFAULT_MODE`，默认 `side`。其他模型名也使用它，含 `haiku` 的模型名使用临时旁支。 |

`X-Muse-Mode: side|main|ephemeral` 可覆盖模型的模式。`X-Muse-Session` 指定现有 Muse 旁支 ID，优先使用该旁支，清理时保留原对话。需要同时维持多场对话时，为每场设置不同的 `X-Muse-Conversation` 值，并在后续请求中沿用。响应的 `X-Muse-Conversation` 是供管理接口使用的派生编号；`X-Muse-Session-Id` 是 Muse 旁支 ID（主对话为空），`X-Muse-Mode` 是实际模式。

## 接口与管理

- 模型列表和详情：`GET /v1/models`、`GET /v1/models/{id}`。
- 生成与计数：`POST /v1/chat/completions`、`POST /v1/messages`、`POST /v1/messages/count_tokens`、`POST /v1/responses`。
- 管理员用 `ADMIN_TOKEN` 访问 `GET /api/compat/status`、`DELETE /api/compat/sessions/{conversation_key}`、`POST /api/compat/cleanup`。传入 `{"all":false}` 清理空闲会话及超过 10 分钟的遗留临时旁支；`{"all":true}` 同时清理全部非进行中的持久映射。Muse 主对话与显式指定的旁支会保留。

环境变量与默认值见 [`.env.example`](../.env.example)，也可通过 `/api/settings` 的 `api` 区段热更新。单次请求体上限为 20 MiB；转发内容达到 `API_MAX_PROMPT_CHARS` 时优先保留最新用户消息，单条消息仍超限时请拆分后重试。流式请求取得旁支 ID 后即开始发送事件，等待 Muse 完成回复期间每 8 秒发送保活，再分段发送文本和工具调用。
