import { useRef, useState, type ReactElement } from "react";
import {
  AlertCircle, Braces, Copy, Files, KeyRound, Layers3, LoaderCircle, Plug, RefreshCw,
  SquareTerminal, Trash2, Waypoints,
} from "lucide-react";
import { AlertDialog } from "radix-ui";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, EmptyState, Trouble, type Notify } from "@/components/console/primitives";
import { Button, ButtonLink } from "@/components/motion/button/base";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import type { CompatSession, CompatStatus, SettingsView } from "@/lib/contracts";
import { fileSize, stampLabel } from "@/lib/presentation";
import { compatModeLabels } from "@/lib/settings-fields";

const examples = [
  { id: "claude", label: "Claude Code" },
  { id: "openai", label: "OpenAI 兼容" },
  { id: "curl", label: "curl" },
  { id: "files", label: "文件上传" },
  { id: "multipart", label: "Multipart" },
  { id: "conversation", label: "会话复用" },
  { id: "tools", label: "工具调用" },
] as const;
const tabLabels = { scrollLeft: "向左浏览接入示例", scrollRight: "向右浏览接入示例" };
const protocolLabels = { openai: "OpenAI", anthropic: "Anthropic", responses: "Responses" };
const keyPlaceholder = "YOUR_API_KEY";
type Example = typeof examples[number]["id"];
type FeatureSettings = Pick<SettingsView["api"], "files_enabled" | "conversations_enabled">;
type SessionAction = { kind: "delete"; key: string } | { kind: "cleanup"; all: boolean };

function ApiStatus({ status }: { status: CompatStatus }) {
  const { stats, files } = status;
  return <section className="info-snapshot api-snapshot" aria-label="API 运行状态">
    <dl className="panel info-kpi-grid">
      <div className="info-kpi">
        <dt><Plug size={16} aria-hidden="true" />API 状态</dt>
        <dd>
          <Badge tone={status.enabled ? "success" : "neutral"}>{status.enabled ? "已启用" : "已停用"}</Badge>
          <p className="info-kpi-detail">工具调用{status.tools_enabled ? "已启用" : "已停用"}</p>
        </dd>
      </div>
      <div className="info-kpi">
        <dt><Waypoints size={16} aria-hidden="true" />默认会话模式</dt>
        <dd><Badge tone="info">{compatModeLabels[status.default_mode]}</Badge></dd>
      </div>
      <div className="info-kpi">
        <dt><KeyRound size={16} aria-hidden="true" />密钥</dt>
        <dd>
          <Badge tone={status.keys_configured ? "success" : "neutral"}>{status.keys_configured ? "已配置" : "未配置"}</Badge>
          {!status.keys_configured && <p className="info-kpi-detail">
            {status.admin_token_configured ? <>使用 <code className="technical">ADMIN_TOKEN</code></>
              : <><code className="technical">ADMIN_TOKEN</code> 也未配置</>}
          </p>}
        </dd>
      </div>
      <div className="info-kpi">
        <dt><Braces size={16} aria-hidden="true" />请求总数</dt>
        <dd>
          <span className="info-kpi-value">{stats.requests_total}</span>
          <p className="info-kpi-detail info-counts"><span>进行中 {stats.active_requests}</span><span>错误 {stats.errors_total}</span></p>
          <p className="info-kpi-detail info-counts"><span>全局限流 {stats.rate_limited_total}</span><span>重试 {stats.retried_total}</span></p>
        </dd>
      </div>
      <div className="info-kpi api-file-kpi">
        <dt><Files size={16} aria-hidden="true" />上传文件</dt>
        <dd><span className="info-kpi-value">{files.count}</span><span className="info-kpi-detail">{fileSize(files.bytes)}</span></dd>
      </div>
    </dl>
  </section>;
}

function ConfigCopy({ label, value, notify }: { label: string; value: string; notify: Notify }) {
  return <Button variant="outline" size="sm" className="action-button" aria-label={`复制 ${label}`}
    onClick={() => void copyText(value, `已复制 ${label}`, notify)}>
    <Copy size={14} aria-hidden="true" />复制
  </Button>;
}

function ApiConfig({ features, notify }: { features?: FeatureSettings; notify: Notify }) {
  const origin = window.location.origin;
  const openai = `${origin}/v1`;
  const chat = `${openai}/chat/completions`;
  const filesNote = features?.files_enabled === false ? "文件上传已停用。可在「API 兼容」中开启。" : undefined;
  const disabledNotes: Partial<Record<Example, string>> = {
    files: filesNote,
    multipart: filesNote,
    conversation: features?.conversations_enabled === false ? "conversation_id 已停用。可在「API 兼容」中开启。" : undefined,
  };
  const snippets = {
    claude: [
      { label: "Bash / Zsh", value: `export ANTHROPIC_BASE_URL="${origin}"
export ANTHROPIC_AUTH_TOKEN=${keyPlaceholder}
export ANTHROPIC_MODEL=muse-side
export ANTHROPIC_SMALL_FAST_MODEL=muse-ephemeral
claude` },
      { label: "PowerShell", value: `$env:ANTHROPIC_BASE_URL = "${origin}"
$env:ANTHROPIC_AUTH_TOKEN = "${keyPlaceholder}"
$env:ANTHROPIC_MODEL = "muse-side"
$env:ANTHROPIC_SMALL_FAST_MODEL = "muse-ephemeral"
claude` },
    ],
    openai: [
      { label: "OpenAI Python SDK", value: `from openai import OpenAI

client = OpenAI(base_url="${openai}", api_key="${keyPlaceholder}")
response = client.chat.completions.create(
    model="muse-side",
    messages=[{"role": "user", "content": "你好"}],
)
print(response.choices[0].message.content)` },
    ],
    curl: [
      { label: "Chat Completions", value: `curl "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "messages": [{"role": "user", "content": "你好"}]
  }'` },
      { label: "Messages", value: `curl "${origin}/v1/messages" \\
  -H 'x-api-key: ${keyPlaceholder}' \\
  -H 'anthropic-version: 2023-06-01' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好"}]
  }'` },
    ],
    files: [
      { label: "上传文件并获取 ID", value: `curl "${openai}/files" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -F file=@prompt.md -F purpose=user_data` },
      { label: "在消息中引用", value: `# 将 file-xxxx 替换为上传返回的 id
curl "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "请总结这个文件。"},
      {"type":"file","file":{"file_id":"file-xxxx"}}
    ]}]
  }'` },
      { label: "或使用 muse_files 扩展", value: `# 将 file-xxxx 替换为上传返回的 id
curl "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "messages": [{"role": "user", "content": "请总结这个文件。"}],
    "muse_files": {"context": ["file-xxxx"]}
  }'` },
    ],
    multipart: [
      { label: "Chat Completions（multipart/form-data）", value: `# tools.json 保存工具定义数组，格式见「工具调用」示例。
curl "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -F 'request={"model":"muse-side"}' \\
  -F 'system_prompt=@system.md' \\
  -F 'user_prompt=@prompt.md' \\
  -F 'context=@context.md' \\
  -F 'tools=@tools.json;type=application/json'` },
    ],
    conversation: [
      { label: "用 conversation_id 继续对话", value: `# 下一轮沿用响应体的 conversation_id（也见响应头 X-Muse-Conversation）。
curl -i "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "conversation_id": "demo-42",
    "messages": [{"role": "user", "content": "记住：项目代号是青鸟。"}]
  }'` },
    ],
    tools: [
      { label: "指定工具并关闭并行调用", value: `curl "${chat}" \\
  -H 'Authorization: Bearer ${keyPlaceholder}' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "model": "muse-side",
    "messages": [{"role": "user", "content": "东京的天气如何？"}],
    "tools": [{"type": "function", "function": {
      "name": "get_weather",
      "description": "查询城市天气",
      "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"]
      }
    }}],
    "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
    "parallel_tool_calls": false
  }'` },
    ],
  } satisfies Record<Example, { label: string; value: string }[]>;

  return <section className="panel api-panel api-config" aria-labelledby="api-config-title">
    <Tabs<Example> defaultValue="claude" variant="segment" labels={tabLabels}>
      <header className="api-section-head">
        <div className="section-heading"><SquareTerminal size={19} aria-hidden="true" /><h2 id="api-config-title">接入配置</h2></div>
        <TabsList className="api-tab-track" wrapperClassName="api-tab-rail" aria-label="接入示例">
          {examples.map(({ id, label }) => <TabsTrigger key={id} value={id} className="api-tab">{label}</TabsTrigger>)}
        </TabsList>
      </header>
      <div className="api-url-grid">
        {[["OpenAI 兼容", openai], ["Anthropic / Claude Code", origin]].map(([label, value]) => (
          <div className="api-url" key={label}>
            <div><strong>{label} Base URL</strong><code className="technical">{value}</code></div>
            <ConfigCopy label={`${label} Base URL`} value={value} notify={notify} />
          </div>
        ))}
      </div>
      <p className="api-supporting">将 <code>{keyPlaceholder}</code> 替换为 API 密钥；未配置 API 密钥时可使用 <code>ADMIN_TOKEN</code>。</p>
      {examples.map(({ id }) => <TabsContent key={id} value={id} className="api-snippet-pane">
        {disabledNotes[id] && <p className="api-supporting api-snippet-note">{disabledNotes[id]}</p>}
        <div className="api-snippet-grid" data-pair={snippets[id].length > 1}>
          {snippets[id].map(({ label, value }) => <div className="api-preview" key={label}>
            <div className="api-preview-bar"><span>{label}</span><ConfigCopy label={`${label} 示例`} value={value} notify={notify} /></div>
            <pre className="api-code"><code>{value}</code></pre>
          </div>)}
        </div>
      </TabsContent>)}
    </Tabs>
  </section>;
}

function ApiModels({ models }: { models: CompatStatus["models"] }) {
  return <section className="panel api-panel api-models" aria-labelledby="api-models-title">
    <div className="section-heading"><Braces size={19} aria-hidden="true" /><h2 id="api-models-title">模型与会话模式</h2></div>
    <p className="api-supporting">旁支对话按客户端会话隔离；主对话与同一账号的 IM 和网页共享。</p>
    {models.length ? <table className="api-model-table" aria-labelledby="api-models-title">
      <thead><tr><th scope="col">模型 ID</th><th scope="col">模式</th><th scope="col">说明</th></tr></thead>
      <tbody>
        {models.map(({ id, mode, description }) => <tr key={id}>
          <th scope="row"><code className="technical">{id}</code></th>
          <td>{mode === "default" ? "跟随默认" : compatModeLabels[mode]}</td>
          <td>{description}</td>
        </tr>)}
      </tbody>
    </table> : <p className="api-supporting">暂无可用模型</p>}
    <dl className="api-header-hints api-supporting">
      <div><dt><code>X-Muse-Mode</code></dt><dd>覆盖会话模式：<code>side</code>、<code>main</code> 或 <code>ephemeral</code>。</dd></div>
      <div><dt><code>X-Muse-Session</code></dt><dd>填入会话 ID，继续使用已有的旁支对话。</dd></div>
    </dl>
  </section>;
}

function ConfirmRemoval({ trigger, name, onConfirm }: { trigger: ReactElement; name?: string; onConfirm: () => void }) {
  const confirmed = useRef(false);
  return <AlertDialog.Root>
    <AlertDialog.Trigger asChild>{trigger}</AlertDialog.Trigger>
    <AlertDialog.Portal>
      <AlertDialog.Overlay className="acp-dialog-overlay" />
      <AlertDialog.Content className="panel acp-dialog" onCloseAutoFocus={(event) => {
        if (!confirmed.current) return;
        confirmed.current = false;
        event.preventDefault();
        document.getElementById("api-sessions-title")?.focus({ preventScroll: true });
      }}>
        <AlertDialog.Title>{name ? "删除 API 会话？" : "清理全部 API 会话？"}</AlertDialog.Title>
        <AlertDialog.Description>{name
          ? `将删除「${name}」的 API 会话，正在使用此会话的客户端可能中断。`
          : "将清理 API 会话及到期的上传文件，正在使用的客户端可能中断。"}</AlertDialog.Description>
        <div className="acp-dialog-actions">
          <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
          <AlertDialog.Action asChild>
            <Button variant="outline" className="action-button acp-confirm" onClick={() => {
              confirmed.current = true;
              onConfirm();
            }}>{name ? "删除会话" : "清理全部"}</Button>
          </AlertDialog.Action>
        </div>
      </AlertDialog.Content>
    </AlertDialog.Portal>
  </AlertDialog.Root>;
}

function SessionIdCopy({ id, label, name, notify }: { id: string; label: "会话 ID" | "conversation_id"; name: string; notify: Notify }) {
  const technical = label === "conversation_id";
  const suffix = technical ? ` ${label}` : label;
  return <Button variant="ghost" size="sm" className="api-session-id" title={id} aria-label={`复制「${name}」的${suffix}`}
    onClick={() => void copyText(id, `已复制${suffix}`, notify)}>
    <span className={technical ? "technical" : undefined}>{label}</span>
    <code>{id}</code><Copy size={13} aria-hidden="true" />
  </Button>;
}

function ApiSessions({ sessions, busy, operation, notify, onRun }: {
  sessions: CompatSession[]; busy: boolean; operation?: SessionAction; notify: Notify;
  onRun: (action: SessionAction) => void;
}) {
  const cleaningIdle = operation?.kind === "cleanup" && !operation.all;
  const cleaningAll = operation?.kind === "cleanup" && operation.all;
  const CleanupIcon = cleaningAll ? LoaderCircle : Trash2;
  return <section className="panel api-panel api-sessions" aria-labelledby="api-sessions-title">
    <header className="api-section-head">
      <div className="section-heading"><Layers3 size={19} aria-hidden="true" /><h2 id="api-sessions-title" tabIndex={-1}>API 旁支对话</h2></div>
      <div className="page-actions">
        <Button variant="outline" size="sm" className="action-button" disabled={busy} aria-busy={cleaningIdle}
          onClick={() => onRun({ kind: "cleanup", all: false })}>
          {cleaningIdle && <LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />}清理空闲
        </Button>
        <ConfirmRemoval onConfirm={() => onRun({ kind: "cleanup", all: true })}
          trigger={<Button variant="outline" size="sm" className="action-button" disabled={busy || !sessions.length} aria-busy={cleaningAll}>
            <CleanupIcon size={15} className={cleaningAll ? "motion-safe:animate-spin" : ""} aria-hidden="true" />清理全部
          </Button>} />
      </div>
    </header>
    {sessions.length ? <ul className="api-session-list">
      {sessions.map((session) => {
        const { conversation_key: key, conversation_id: conversationId, session_id: id,
          title, mode, protocol, model, client, turns, last_used_at: used } = session;
        const name = title || "未命名对话";
        const removing = operation?.kind === "delete" && operation.key === key;
        return <li className="api-session-row" key={key}>
          <div className="api-session-name">
            <h3>{name}</h3>
            <div className="api-session-key"><span>会话键</span><code title={key}>{key}</code></div>
            {(id || conversationId) && <div className="api-session-ids">
              {id && <SessionIdCopy id={id} label="会话 ID" name={name} notify={notify} />}
              {conversationId && <SessionIdCopy id={conversationId} label="conversation_id" name={name} notify={notify} />}
            </div>}
          </div>
          <dl className="api-session-meta">
            <div><dt>模式</dt><dd>{compatModeLabels[mode]}</dd></div>
            <div><dt>客户端</dt><dd>{client || "—"}</dd></div>
            <div><dt>模型</dt><dd><code>{model}</code></dd></div>
            <div><dt>协议</dt><dd>{protocolLabels[protocol]}</dd></div>
            <div><dt>轮数</dt><dd>{turns}</dd></div>
            <div><dt>最近使用</dt><dd><time dateTime={used}>{stampLabel(used)}</time></dd></div>
          </dl>
          <ConfirmRemoval name={name} onConfirm={() => onRun({ kind: "delete", key })}
            trigger={<Button variant="outline" size="sm" className="action-button api-session-delete"
              disabled={busy} aria-busy={removing} aria-label={`删除「${name}」`}>
              {removing && <LoaderCircle size={14} className="motion-safe:animate-spin" aria-hidden="true" />}删除
            </Button>} />
        </li>;
      })}
    </ul> : <EmptyState title="暂无 API 会话" icon={<Layers3 size={22} aria-hidden="true" />}>
      通过接入配置发起对话后，可在这里查看会话。
    </EmptyState>}
  </section>;
}

export function ApiAccessPage({ api, notify, go }: { api: ConsoleApi; notify: Notify; go: (page: "settings" | "cookie") => void }) {
  const { data, error, loading, refresh, update } = useResource(api.compatStatus);
  const { data: settings, refresh: refreshSettings } = useResource(api.getSettings);
  const [operation, setOperation] = useState<SessionAction>();
  const busy = loading || !!operation;
  const manageDisabled = busy || !!error;

  async function run(action: SessionAction) {
    if (manageDisabled) return;
    setOperation(action);
    try {
      if (action.kind === "delete") {
        const result = await api.deleteCompatSession(action.key);
        if (!result.ok || result.conversation_key !== action.key) throw new ApiError(0, "服务未确认删除，请重试。");
        update((status) => status && { ...status, sessions: status.sessions.filter(({ conversation_key }) => conversation_key !== action.key) });
        notify({ title: result.removed ? "已删除 API 会话" : "该 API 会话已不存在", status: "success" });
      } else {
        const result = await api.cleanupCompat(action.all);
        if (!result.ok) throw new ApiError(0, "服务未确认清理，请重试。");
        notify({ title: "API 清理完成", description: `已清理 ${result.removed} 个会话、${result.files_removed} 个文件`, status: "success" });
      }
      await refresh();
    } catch (failure) {
      notify({ title: action.kind === "delete" ? "删除 API 会话失败" : "清理 API 会话失败",
        description: errorText(failure), status: "error" });
    } finally {
      setOperation(undefined);
    }
  }

  return <div className="page api-access-page">
    <header className="page-heading api-access-heading">
      <h1>API 接入</h1>
      <div className="page-actions">
        <Button variant="outline" size="sm" className="action-button" onClick={() => go("cookie")}>
          <Waypoints size={15} />账号管理
        </Button>
        <Button variant="outline" size="sm" className="action-button" disabled={busy} aria-busy={loading}
          onClick={() => { void refresh(); void refreshSettings(); }}>
          <RefreshCw size={15} className={loading ? "motion-safe:animate-spin" : ""} aria-hidden="true" />刷新状态
        </Button>
      </div>
    </header>
    <div className="api-sections">
      {!!error && <Trouble retry={() => void refresh()}>{errorText(error, "读取 API 状态失败。")}</Trouble>}
      {!data && loading && <Busy>正在读取 API 状态</Busy>}
      {data && <ApiStatus status={data} />}
      {data && !data.enabled && <div className="api-disabled">
        <AlertCircle size={18} aria-hidden="true" />
        <p>在系统设置的「API 兼容」中启用后，即可连接客户端。</p>
        <ButtonLink href="/settings" variant="outline" size="sm" className="action-button" onClick={(event) => {
          if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          go("settings");
        }}>前往设置</ButtonLink>
      </div>}
      <ApiConfig features={settings?.api} notify={notify} />
      {data && <>
        <ApiModels models={data.models} />
        <ApiSessions sessions={data.sessions} busy={manageDisabled} operation={operation} notify={notify}
          onRun={(action) => void run(action)} />
      </>}
    </div>
  </div>;
}
