import { useRef, useState, type ReactElement } from "react";
import {
  AlertCircle, Braces, Copy, KeyRound, Layers3, LoaderCircle, Plug, RefreshCw,
  SquareTerminal, Trash2, Waypoints,
} from "lucide-react";
import { AlertDialog } from "radix-ui";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, EmptyState, Trouble, type Notify } from "@/components/console/primitives";
import { Button, ButtonLink } from "@/components/motion/button/base";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import type { CompatSession, CompatStatus } from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";
import { compatModeLabels } from "@/lib/settings-fields";

const clients = [
  { id: "claude", label: "Claude Code" },
  { id: "openai", label: "OpenAI 兼容" },
  { id: "curl", label: "curl" },
] as const;
const tabLabels = { scrollLeft: "向左浏览接入示例", scrollRight: "向右浏览接入示例" };
const protocolLabels = { openai: "OpenAI", anthropic: "Anthropic", responses: "Responses" };
const keyPlaceholder = "YOUR_API_KEY";
type Client = typeof clients[number]["id"];
type SessionAction = { kind: "delete"; key: string } | { kind: "cleanup"; all: boolean };

function ApiStatus({ status }: { status: CompatStatus }) {
  const { stats } = status;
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
        </dd>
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

function ApiConfig({ notify }: { notify: Notify }) {
  const origin = window.location.origin;
  const openai = `${origin}/v1`;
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
      { label: "Python · OpenAI SDK", value: `from openai import OpenAI

client = OpenAI(base_url="${openai}", api_key="${keyPlaceholder}")
response = client.chat.completions.create(
    model="muse-side",
    messages=[{"role": "user", "content": "你好"}],
)
print(response.choices[0].message.content)` },
    ],
    curl: [
      { label: "Chat Completions", value: `curl "${openai}/chat/completions" \\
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
  } satisfies Record<Client, { label: string; value: string }[]>;

  return <section className="panel api-panel api-config" aria-labelledby="api-config-title">
    <Tabs<Client> defaultValue="claude" variant="segment" labels={tabLabels}>
      <header className="api-section-head">
        <div className="section-heading"><SquareTerminal size={19} aria-hidden="true" /><h2 id="api-config-title">接入配置</h2></div>
        <TabsList className="api-tab-track" wrapperClassName="api-tab-rail" aria-label="客户端示例">
          {clients.map(({ id, label }) => <TabsTrigger key={id} value={id} className="api-tab">{label}</TabsTrigger>)}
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
      <p className="api-supporting">将 <code>{keyPlaceholder}</code> 替换为 API 密钥或 <code>ADMIN_TOKEN</code>。</p>
      {clients.map(({ id }) => <TabsContent key={id} value={id} className="api-snippet-pane">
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
    <p className="api-supporting">旁支对话按客户端会话隔离并复用；主对话与 IM、网页共享。</p>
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
          : "将清理所有 API 会话，正在使用的客户端可能中断。"}</AlertDialog.Description>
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

function ApiSessions({ sessions, busy, operation, notify, onRun }: {
  sessions: CompatSession[]; busy: boolean; operation?: SessionAction; notify: Notify; onRun: (action: SessionAction) => void;
}) {
  const cleaningIdle = operation?.kind === "cleanup" && !operation.all;
  const cleaningAll = operation?.kind === "cleanup" && operation.all;
  const cleanupDisabled = busy || !sessions.length;
  const CleanupIcon = cleaningAll ? LoaderCircle : Trash2;
  return <section className="panel api-panel api-sessions" aria-labelledby="api-sessions-title">
    <header className="api-section-head">
      <div className="section-heading"><Layers3 size={19} aria-hidden="true" /><h2 id="api-sessions-title" tabIndex={-1}>API 旁支对话</h2></div>
      <div className="page-actions">
        <Button variant="outline" size="sm" className="action-button" disabled={cleanupDisabled} aria-busy={cleaningIdle}
          onClick={() => onRun({ kind: "cleanup", all: false })}>
          {cleaningIdle && <LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />}清理空闲
        </Button>
        <ConfirmRemoval onConfirm={() => onRun({ kind: "cleanup", all: true })}
          trigger={<Button variant="outline" size="sm" className="action-button" disabled={cleanupDisabled} aria-busy={cleaningAll}>
            <CleanupIcon size={15} className={cleaningAll ? "motion-safe:animate-spin" : ""} aria-hidden="true" />清理全部
          </Button>} />
      </div>
    </header>
    {sessions.length ? <ul className="api-session-list">
      {sessions.map((session) => {
        const { conversation_key: key, session_id: id, title, mode, protocol, model, client, turns, last_used_at: used } = session;
        const name = title || "未命名对话";
        const removing = operation?.kind === "delete" && operation.key === key;
        return <li className="api-session-row" key={key}>
          <div className="api-session-name">
            <h3>{name}</h3>
            <div className="api-session-key"><span>会话键</span><code title={key}>{key}</code></div>
            {id && <Button variant="ghost" size="sm" className="api-session-id" title={id} aria-label={`复制「${name}」的会话 ID`}
              onClick={() => void copyText(id, "已复制会话 ID", notify)}>
              <span>会话 ID</span><code>{id}</code><Copy size={13} aria-hidden="true" />
            </Button>}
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

export function ApiAccessPage({ api, notify, go }: { api: ConsoleApi; notify: Notify; go: (page: "settings") => void }) {
  const { data, error, loading, refresh, update } = useResource(api.compatStatus);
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
        notify({ title: result.removed ? `已清理 ${result.removed} 个 API 会话`
          : action.all ? "暂无可清理会话" : "暂无空闲会话", status: "success" });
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
      <div><h1>API 接入</h1><p>通过 OpenAI 或 Anthropic 兼容接口，将 Muse 接入 Claude Code 等客户端。</p></div>
      <div className="page-actions">
        <Button variant="outline" size="sm" className="action-button" disabled={busy} aria-busy={loading} onClick={() => void refresh()}>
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
      <ApiConfig notify={notify} />
      {data && <>
        <ApiModels models={data.models} />
        <ApiSessions sessions={data.sessions} busy={manageDisabled} operation={operation} notify={notify}
          onRun={(action) => void run(action)} />
      </>}
    </div>
  </div>;
}
