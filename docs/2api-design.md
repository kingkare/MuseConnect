# 2API v2 后端设计

## 实现基线

在 v0.6.0 上增量扩展：保留三套 `/v1` 协议的请求归一化、`Transcript` 的增量同步与字符预算、`<muse_tool>` 文本协议、旁支归属和 `MessageRouter.send_from_web` 的回复归属记录。上游沿用官方 `muse-cli` SDK，由部署者使用自己的 Muse Cookie；出站代理继续由现有 `ProxyManager` 管理。新字段均可省略，开关和限额沿用 `RuntimeSettingsManager` 的 `api` 区段热更新。

文件沿用本地数据目录与 `StateStore`，在流入时限制体积和配额；引用统一展开成提示词。工具参数在答复发给客户端前校验，修正请求沿用当前旁支。显式会话按密钥与逻辑 ID 寻址；不传 ID 时沿用原指纹匹配。入口锁串行化同一会话的回合，断开客户端后由原任务处理完毕。自动退避只用于尚未进入发送阶段的操作。

## 会话：一条映射、一个入口锁

SQLite `kv_state` 的 `compat:sessions` 仍是一个 JSON 对象，键为内部 `conversation_key`。持久记录的键由 API 密钥指纹和逻辑 ID 派生；`ephemeral:<随机值>` 键仅用于临时回合的崩溃回收。记录结构如下（时间为 UTC）：

```json
{
  "<conversation_key>": {
    "conversation_key": "<conversation_key>",
    "conversation_id": "release-notes:2026-12",
    "owner": "<API 密钥指纹>",
    "session_id": "<Muse 旁支 ID；主对话为 null>",
    "mode": "side",
    "owned": true,
    "title": "发布步骤",
    "client": "Claude Code",
    "model": "muse-side",
    "protocol": "anthropic",
    "created_at": "2026-12-10T00:00:00Z",
    "last_used_at": "2026-12-10T00:00:30Z",
    "expires_at": "2026-12-13T00:00:30Z",
    "turns": 1,
    "rebuilds": 0,
    "synced": 1,
    "prefix_hash": "<客户端已同步的消息摘要>",
    "reply_hash": "<助手回复摘要>",
    "reply_count": 1,
    "tools_hash": "<本轮工具提示摘要>",
    "system_hash": "<系统提示摘要>"
  }
}
```

- 新增 `conversation_id`、`owner`、`rebuilds` 和 `expires_at`。`rebuilds` 计已换成新旁支的重建次数；`expires_at` 是写入时按空闲期限计算的快照，读取时结合 `last_used_at` 与当前期限计算，热更新立即生效。`0` 小时对应 `null`。历史正文留在客户端和 Muse，索引保留同步摘要。
- 首次遇到命中旧指纹的 v0.6.0 记录时，在其入口锁内领用原旁支，补齐归属并迁移索引键。省略逻辑 ID 的请求仍按旧指纹匹配，服务器签发的 ID 可以在下一轮显式回传。显式 ID 已有映射时，即使完整历史发生变化，也在同一 Muse 线程中发送。
- 入口锁按会话索引键分配；同键等待使用 `asyncio.Lock` 的 FIFO 顺序，期限内未取到锁返回 409。创建、回合提交和删除都持有入口锁；删除或绑定已有 Muse 旁支时，还持有该 Muse 线程的锁。定时清理跳过已占用的入口。存储写锁只保护索引的读改写。
- 请求开始发送前，将该条索引写成未同步状态；成功解析回复后提交新摘要和轮数。HTTP 客户端断开时，独立回合任务继续执行，记录状态并在 `finally` 释放锁和并发名额。确认复用旁支已消失或收到发送阶段的明确线程拒绝时，最多重建一次。读取回复阶段报错时保留本轮已尝试发送的事实，交给客户端决定下一步。

## 文件：流入时计量，过期后回收

`compat:files` 是同库的单一 JSON 索引：`files` 按 ID 保存归属、显示名、类型、用途、上传字节数、SHA-256 和时间。到期时移除 blob 和文件元数据，仅在 `expired` 保留 ID 到密钥指纹的映射，以区分本人过期的引用与其他不可见 ID。规范化后的 UTF-8 字节位于 `<data_dir>/compat_files/<id>.txt`，有权限位的系统以 `0600` 创建；哈希对应这些字节。模拟运行使用内存索引和 `compat_files/mock/` 子目录，避免启动时误回收正式环境的文件。

multipart 在读取过程中校验单文件和本密钥剩余配额，同密钥上传串行计量；较大的临时件由临时文件承接。持久化时，先写由服务签发 ID 命名的 blob，再更新索引。启动时、授权请求触发的十分钟节流清扫及管理员清理都会处理过期和遗留 blob。活动记录只采集文件 ID、大小、哈希前 12 位和协议。

## 工具与运行边界

三套协议共用工具校验与内部修正，复用锁内的 Muse 旁支。`jsonschema` 已由 `mcp` 引入；Schema 引用限制在当前定义内。参数校验只把规则名和调用序号交给修正提示，客户端收到分片前已得到通过校验的完整参数。

`tool_choice` 只是随提示词下发的请求，上游没有强制执行的接口，因此「要求调用却只回文本」必须在服务端兜住。`required` 或指定名称时，无调用先重发一次追问；仍无调用则报 `tool_call_required`，而不是把开场白当成回合结果。`auto` 下明确的文本答案照常结束，但若回复只是「我先看看…」「Checking for note.txt…」这类计划式短句，追问后仍无调用同样报 `tool_call_required`——计划式文本被当作回合结果正是 issue #6 里客户端静默失败的成因。同一工具同一参数的连续重复在两处设限：工具结果附 `[熔断]` 提示，历史里连续次数达到 `API_TOOL_REPEAT_LIMIT` 时拒绝发送并返回 `tool_loop_detected`。两处默认开启，均可在 `/api/settings` 调整。加上参数修正，单个请求的上游发送次数上界为 `1 + API_TOOL_REPAIR_RETRIES + 1`。

上传计量、按密钥的 60 秒滑动窗口、全局执行中的回合数及入口锁均在同一服务进程管理。等入口锁的请求尚未占用全局回合名额。创建旁支和发送前读取可退避重试；发送后的超时和不确定结果由客户端结合上轮状态处理。对仍可能重建的流式旁支回合，响应头等待到实际线程已确定，避免将旧 ID 交给客户端。

## 公开项目对照

| 项目与许可 | 采用或舍弃的接口思路 |
| --- | --- |
| New API，[README / AGPL-3.0（含第 7 节附加条款）](https://github.com/QuantumNous/new-api/blob/main/README.md)，[中继接口](https://github.com/QuantumNous/new-api-docs/blob/main/docs/en/api/index.md) | 采用共享请求模型、按客户端协议输出事件的分层方式，方便各 SDK 消费自己的工具调用格式。保留当前单 Muse 上游与单服务进程，不引入多供应商路由或跨节点执行状态。 |
| LiteLLM，[社区部分 MIT，企业目录单独许可](https://github.com/BerriAI/litellm/blob/main/LICENSE)，[端点文档](https://docs.litellm.ai/docs/supported_endpoints)、[错误参考](https://github.com/BerriAI/litellm-docs/blob/main/docs/proxy/error_reference.md) | 采用独立 Files 资源和按协议返回稳定错误类别的接口思路。文件 ID 由 MuseConnect 本地管理，会话 ID 绑定 Muse 对话；舍弃供应商原生文件透传、跨供应商回退和发送后的自动重试。 |

仅对照公开 README 和接口文档，按本项目契约独立实现，未复制代码。部分网页转 API 项目使用的指纹或 TLS 模仿、IP 轮换及规避上游审计的做法均在本次范围之外。
