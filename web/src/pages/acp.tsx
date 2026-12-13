import { useEffect, useState, type ReactElement } from "react";
import {
  Check, Copy, Files, KeyRound, Layers3, LoaderCircle, Plug, RefreshCw,
  ShieldCheck, SquareTerminal, Trash2,
} from "lucide-react";
import { AlertDialog } from "radix-ui";
import { copyText } from "@/components/console/copy";
import { accountName, type Accounts } from "@/components/console/accounts";
import { Badge, Busy, EmptyState, Trouble, type Notify } from "@/components/console/primitives";
import { ConsoleSelect } from "@/components/console/select";
import { Button } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { AcpRemoteThread, AcpStatusResponse } from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";

const editors = [
  { id: "zed", label: "Zed", destination: "合并到 settings.json" },
  { id: "codeg", label: "Codeg", destination: "粘贴到 Distribution (JSON)" },
  { id: "cli", label: "CLI 命令", destination: "终端" },
] as const;
const modes = ["local_coding", "cloud_muse"] as const;
const approvals = ["ask", "read_only", "auto"] as const;
const modeOptions = modes.map((value) => [value, value] as const);
const approvalOptions = approvals.map((value) => [value, value] as const);
const cli = "muse-connect";
const adminToken = "<ADMIN_TOKEN>";
const sourcePlaceholder = "<MUSECONNECT_SOURCE_DIR>";
const acpTabsLabels = { scrollLeft: "向左浏览选项", scrollRight: "向右浏览选项" };
const acpFieldClasses = { label: "acp-field-label", field: "acp-input-field", input: "acp-input-text" };
type Editor = typeof editors[number]["id"];
type Transport = "local" | "remote";
type CliFlag = [name: string, value: string];
type ThreadAction = { kind: "close"; thread: AcpRemoteThread } | { kind: "cleanup"; all: boolean };

function bridgeAddress(value: string) {
  const candidate = value.trim();
  if (!/^https?:\/\//i.test(candidate) || /[?#]/.test(candidate)) return undefined;
  try {
    const url = new URL(candidate);
    if (url.username || url.password || url.port === "0") return undefined;
    return url.href.replace(/\/+$/, "").replace(/'/g, "%27");
  } catch {
    return undefined;
  }
}

function configPreview(editor: Editor, flags: CliFlag[], remote: boolean, sourceDir: string) {
  const args = ["acp", ...flags.flat()];
  if (editor === "cli") {
    // Single-quote the URL and token placeholder for PowerShell and POSIX shells.
    if (remote) args.push("--token", adminToken);
    return [cli, ...args.map((arg) => /^[\w-]+$/.test(arg) ? arg : "'" + arg + "'")].join(" ");
  }
  const env = remote ? { ACP_REMOTE_TOKEN: adminToken } : undefined;
  const agent = editor === "zed"
    ? { agent_servers: { [cli]: { type: "custom", command: cli, args, env } } }
    : { id: cli, name: "MuseConnect ACP", distribution: { uvx: { package: sourceDir, cmd: cli, args, env } } };
  // Keep each flag beside its value so either JSON format reads like the command.
  return JSON.stringify(agent, null, 2).replace(/^( +)"args": \[[\s\S]*?^\1\]/m, (_, indent: string) => {
    const lines = [["acp"], ...flags].map((row) => indent + "  " + row.map((arg) => JSON.stringify(arg)).join(", "));
    return indent + '"args": [\n' + lines.join(",\n") + "\n" + indent + "]";
  });
}

function CodePreview({ value }: { value: string }) {
  return <pre className="acp-code"><code>{value.split("\n").map((line, index) => {
    const indent = line.length - line.trimStart().length + 2;
    return <span key={index} style={{ paddingInlineStart: indent + "ch", textIndent: -indent + "ch" }}>{line}</span>;
  })}</code></pre>;
}

function AcpSnapshot({ status }: { status: AcpStatusResponse }) {
  return (
    <section className="info-snapshot acp-snapshot" aria-label="ACP 运行状态">
      <dl className="panel info-kpi-grid">
        <div className="info-kpi">
          <dt><Plug size={16} aria-hidden="true" />ACP 状态</dt>
          <dd>
            <Badge tone={status.enabled ? "success" : "neutral"}>{status.enabled ? "已启用" : "已停用"}</Badge>
            <p className="info-kpi-detail">默认 <code className="technical">{status.default_mode}</code></p>
          </dd>
        </div>
        <div className="info-kpi">
          <dt><ShieldCheck size={16} aria-hidden="true" />审批策略</dt>
          <dd>
            <code className="info-kpi-value info-version">{status.approval_mode}</code>
            <p className="info-kpi-detail">{status.allow_outside_cwd ? "沙箱允许访问工作区外" : "沙箱仅限工作区"}</p>
          </dd>
        </div>
        <div className="info-kpi">
          <dt><KeyRound size={16} aria-hidden="true" />上游 Muse 鉴权</dt>
          <dd><Badge tone={status.mock_mode ? "info" : status.gateway_authenticated ? "success" : "warning"}>
            {status.mock_mode ? "Mock 模式" : status.gateway_authenticated ? "已就绪" : "未认证"}
          </Badge></dd>
        </div>
        <div className="info-kpi">
          <dt><Layers3 size={16} aria-hidden="true" />活跃远程线程数</dt>
          <dd>
            <span className="info-kpi-value">{status.active_remote_threads.length}</span>
            <p className="info-kpi-detail">预热池 {status.warm_pool_size}</p>
          </dd>
        </div>
      </dl>
    </section>
  );
}

function AcpConfig({ status, notify }: { status?: AcpStatusResponse; notify: Notify }) {
  const [editor, setEditor] = useState<Editor>("zed");
  const [transport, setTransport] = useState<Transport>("local");
  const [serverUrl, setServerUrl] = useState(() => window.location.origin);
  const [sourceDir, setSourceDir] = useState("");
  const [selectedMode, setMode] = useState<typeof modes[number]>();
  const [selectedApproval, setApproval] = useState<typeof approvals[number]>();
  const [copiedPreview, setCopiedPreview] = useState<string>();
  const remote = transport === "remote";
  const address = remote ? bridgeAddress(serverUrl) : undefined;
  const mode = selectedMode ?? (status?.default_mode === "cloud_muse" ? "cloud_muse" : "local_coding");
  const approvalMode = status?.approval_mode;
  const approval = selectedApproval ?? (approvalMode === "auto" || approvalMode === "read_only" ? approvalMode : "ask");
  const flags: CliFlag[] = [["--mode", mode], ["--approval", approval]];
  if (address) flags.push(["--remote", address]);
  const preview = remote && !address ? undefined : configPreview(editor, flags, remote, sourceDir.trim() || sourcePlaceholder);
  const canCopy = !!preview && (editor !== "codeg" || !!sourceDir.trim());
  const copied = !!preview && preview === copiedPreview;

  useEffect(() => {
    if (!copiedPreview) return;
    const timer = window.setTimeout(() => setCopiedPreview(undefined), 2200);
    return () => window.clearTimeout(timer);
  }, [copiedPreview]);

  async function copyPreview() {
    if (canCopy && preview && await copyText(preview, "已复制 IDE 配置", notify)) setCopiedPreview(preview);
  }

  return (
    <section className="panel acp-panel acp-generator" aria-labelledby="acp-config-title">
      <Tabs<Editor> value={editor} onValueChange={setEditor} variant="segment" labels={acpTabsLabels}>
        <header className="acp-section-head">
          <div className="section-heading">
            <SquareTerminal size={19} aria-hidden="true" /><h2 id="acp-config-title">生成 IDE 配置</h2>
          </div>
          <TabsList className="acp-segment-track" wrapperClassName="acp-editor-tabs" aria-label="配置格式">
            {editors.map(({ id, label }) => <TabsTrigger className="acp-segment" key={id} value={id}>{label}</TabsTrigger>)}
          </TabsList>
        </header>
        <div className="acp-config-grid">
          <div className="acp-config-controls">
            <div className="acp-transport">
              <p id="acp-transport-label" className="acp-field-label">连接方式</p>
              <Tabs<Transport> value={transport} onValueChange={setTransport} variant="segment" labels={acpTabsLabels}>
                <TabsList className="acp-segment-track acp-transport-track" aria-labelledby="acp-transport-label">
                  <TabsTrigger className="acp-segment" value="local">本机直连</TabsTrigger>
                  <TabsTrigger className="acp-segment" value="remote">远程 Docker 桥接</TabsTrigger>
                </TabsList>
              </Tabs>
              <p className="acp-supporting">{remote
                ? "文件与 Shell 在 IDE 本机沙箱执行，Muse 请求由指定的 MuseConnect 服务器转发。"
                : <>为 IDE 设置 <code>MUSE_CONNECT_DATA_DIR</code>，沿用本机 CLI 的 Cookie 和代理。</>}</p>
            </div>
            {remote && <Input id="acp-server-url" type="url" label="服务器 URL" value={serverUrl} onChange={setServerUrl}
              autoComplete="off" autoCapitalize="off" spellCheck={false}
              classNames={acpFieldClasses}
              error={address ? undefined : "请输入不含凭证、查询参数或片段的 HTTP(S) 地址。"} />}
            {editor === "codeg" && <Input id="acp-codeg-source" label="本机 v0.3 源码目录" value={sourceDir} onChange={setSourceDir}
              autoComplete="off" autoCapitalize="off" spellCheck={false}
              placeholder={sourcePlaceholder} classNames={acpFieldClasses} />}
            <div className="acp-options">
              <ConsoleSelect label="工作模式" options={modeOptions} value={mode} onChange={setMode} />
              <ConsoleSelect label="审批策略" options={approvalOptions} value={approval} onChange={setApproval} />
            </div>
            {remote && <p className="acp-token-note">
              <KeyRound size={16} aria-hidden="true" />
              <span>粘贴后，将 <code>{adminToken}</code> 替换为服务器的 <code>ADMIN_TOKEN</code>。</span>
            </p>}
          </div>
          <div className="acp-preview-column">
            {editors.map(({ id, destination }) => (
              <TabsContent key={id} value={id} className="acp-preview-pane">
                {id === editor && (
                  <div className="acp-preview">
                    <div className="acp-preview-bar">
                      <span>{destination}</span>
                      <Button size="sm" className="action-button acp-copy-button" disabled={!canCopy} onClick={() => void copyPreview()}>
                        {copied ? <Check size={15} aria-hidden="true" /> : <Copy size={15} aria-hidden="true" />}
                        {copied ? "已复制" : "一键复制"}
                      </Button>
                    </div>
                    {preview && <CodePreview value={preview} />}
                  </div>
                )}
              </TabsContent>
            ))}
          </div>
        </div>
      </Tabs>
    </section>
  );
}

function ConfirmThreadAction({ trigger, thread, onConfirm }: {
  trigger: ReactElement; thread?: AcpRemoteThread; onConfirm: () => void;
}) {
  return (
    <AlertDialog.Root>
      <AlertDialog.Trigger asChild>{trigger}</AlertDialog.Trigger>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="acp-dialog-overlay" />
        <AlertDialog.Content className="panel acp-dialog">
          <AlertDialog.Title>{thread ? "关闭远程线程？" : "清理全部远程线程？"}</AlertDialog.Title>
          <AlertDialog.Description>{thread
            ? "将关闭「" + (thread.title || thread.session_id) + "」。正在使用此线程的 IDE 会话可能中断。"
            : "将清理所有远程 ACP 线程，可能中断已连接的 IDE 会话。"}</AlertDialog.Description>
          <div className="acp-dialog-actions">
            <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <Button variant="outline" className="action-button acp-confirm" onClick={onConfirm}>
                {thread ? "关闭线程" : "清理全部"}
              </Button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  );
}

function CleanupAll({ label, busy, cleaning, onRun }: {
  label: string; busy: boolean; cleaning: boolean; onRun: (action: ThreadAction) => void;
}) {
  const Icon = cleaning ? LoaderCircle : Trash2;
  return (
    <ConfirmThreadAction onConfirm={() => onRun({ kind: "cleanup", all: true })}
      trigger={<Button variant="ghost" size="sm" className="action-button" disabled={busy} aria-busy={cleaning}>
        <Icon size={15} className={cleaning ? "motion-safe:animate-spin" : ""} aria-hidden="true" />{label}
      </Button>} />
  );
}

function AcpThreads({ threads, busy, operation, notify, onRun, names }: {
  names: Map<string, string>;
  threads: AcpRemoteThread[]; busy: boolean; operation?: ThreadAction; notify: Notify; onRun: (action: ThreadAction) => void;
}) {
  const cleaningIdle = operation?.kind === "cleanup" && !operation.all;
  return (
    <section className="panel acp-panel acp-threads" aria-labelledby="acp-threads-title" aria-busy={!!operation}>
      <header className="acp-section-head">
        <div className="section-heading">
          <Layers3 size={19} aria-hidden="true" /><h2 id="acp-threads-title">活跃远程线程</h2>
        </div>
        <div className="page-actions">
          <Button variant="outline" size="sm" className="action-button" disabled={busy || !threads.length}
            aria-busy={cleaningIdle} onClick={() => onRun({ kind: "cleanup", all: false })}>
            {cleaningIdle && <LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />}
            一键清理空闲
          </Button>
          <CleanupAll label="清理全部" busy={busy || !threads.length}
            cleaning={operation?.kind === "cleanup" && operation.all} onRun={onRun} />
        </div>
      </header>
      {threads.length ? (
        <ul className="acp-thread-list">
          {threads.map((thread) => {
            const closing = operation?.kind === "close" && operation.thread.session_id === thread.session_id;
            const name = thread.title || "未命名线程";
            return (
              <li className="acp-thread-row" key={thread.session_id}>
                <div className="acp-thread-name">
                  <h3>{name} {names.size > 1 && <Badge>{names.get(thread.account_id) ?? "未知账号"}</Badge>}</h3>
                  <Button variant="ghost" size="sm" className="acp-session-id" title={thread.session_id}
                    aria-label={"复制会话 ID " + thread.session_id}
                    onClick={() => void copyText(thread.session_id, "已复制会话 ID", notify)}>
                    <code>{thread.session_id}</code><Copy size={13} aria-hidden="true" />
                  </Button>
                </div>
                <dl className="acp-thread-meta">
                  <div><dt>轮次</dt><dd>{thread.turn_count}</dd></div>
                  <div><dt>上次使用</dt><dd><time dateTime={thread.last_used_at}>{stampLabel(thread.last_used_at)}</time></dd></div>
                </dl>
                <ConfirmThreadAction thread={thread} onConfirm={() => onRun({ kind: "close", thread })}
                  trigger={<Button variant="outline" size="sm" className="action-button acp-thread-close"
                    disabled={busy} aria-busy={closing} aria-label={"关闭线程 " + name}>
                    {closing && <LoaderCircle size={14} className="motion-safe:animate-spin" aria-hidden="true" />}关闭
                  </Button>} />
              </li>
            );
          })}
        </ul>
      ) : (
        <EmptyState title="暂无活跃远程线程" icon={<Layers3 size={22} aria-hidden="true" />}>
          在 IDE 中使用远程桥接配置开启会话。
        </EmptyState>
      )}
    </section>
  );
}

function AcpCapabilities() {
  return (
    <section className="acp-capabilities" aria-label="ACP 能力参考">
      <article className="panel acp-capability">
        <span className="icon-tile"><SquareTerminal size={16} aria-hidden="true" /></span>
        <div><h2>本地编码沙箱</h2><p>10 个本地工具、Unified Diff 预览与后台 Shell。</p></div>
      </article>
      <article className="panel acp-capability">
        <span className="icon-tile"><Files size={16} aria-hidden="true" /></span>
        <div><h2>记忆与会话持久化</h2><p><code>AGENTS.md</code>、<code>@file</code>、默认 240k 字符自动压缩与断点恢复。</p></div>
      </article>
      <article className="panel acp-capability">
        <span className="icon-tile"><Plug size={16} aria-hidden="true" /></span>
        <div><h2>MCP 客户端桥接</h2><p>stdio、Streamable HTTP、SSE，自动识别只读提示。</p></div>
      </article>
    </section>
  );
}

export function AcpPage({ api, notify, accounts }: { api: ConsoleApi; notify: Notify; accounts: Accounts }) {
  const service = accounts.data?.find((row) => row.is_service);
  const resource = useResource(api.getAcpStatus);
  const { data, loading, error, refresh, update } = resource;
  const [operation, setOperation] = useState<ThreadAction>();
  const busy = loading || !!operation;
  const manageDisabled = busy || !!error;

  async function run(action: ThreadAction) {
    if (manageDisabled) return;
    setOperation(action);
    try {
      if (action.kind === "close") {
        const id = action.thread.session_id;
        const result = await api.deleteAcpSession(id);
        if (!result.ok || result.session_id !== id) throw new Error("Thread closure not confirmed");
        update((status) => status && {
          ...status, active_remote_threads: status.active_remote_threads.filter((thread) => thread.session_id !== id),
        });
        notify({ title: "已关闭远程线程", status: "success" });
      } else {
        const result = await api.cleanupAcpThreads(action.all);
        if (!result.ok) throw new Error("Thread cleanup not confirmed");
        notify({ title: result.removed ? "已清理 " + result.removed + " 个远程线程"
          : action.all ? "暂无可清理线程" : "暂无空闲线程", status: "success" });
      }
      await refresh();
    } catch (failure) {
      const title = action.kind === "close" ? "关闭远程线程失败" : "清理远程线程失败";
      notify({ title, description: errorText(failure), status: "error" });
    } finally {
      setOperation(undefined);
    }
  }

  return (
    <div className="page acp-page">
      <header className="page-heading acp-heading">
        <div>
          <h1>ACP 接入</h1>
          {service && <p>新建远程线程使用 {accountName(service)}</p>}
        </div>
        <div className="page-actions">
          <Button variant="outline" size="sm" className="action-button" disabled={busy} aria-busy={loading}
            onClick={() => void refresh()}>
            <RefreshCw size={15} className={loading ? "motion-safe:animate-spin" : ""} aria-hidden="true" />刷新状态
          </Button>
          <CleanupAll label="清理全部线程" busy={manageDisabled || !data?.active_remote_threads.length}
            cleaning={operation?.kind === "cleanup" && operation.all} onRun={(action) => void run(action)} />
        </div>
      </header>
      <div className="acp-sections">
        {!!error && <Trouble retry={() => void refresh()}>{errorText(error, "读取 ACP 状态失败。")}</Trouble>}
        {!data && loading && <Busy>正在读取 ACP 状态</Busy>}
        {data && <AcpSnapshot status={data} />}
        <AcpConfig status={data} notify={notify} />
        {data && <AcpThreads threads={data.active_remote_threads} busy={manageDisabled} operation={operation}
          names={new Map(accounts.data?.map((row) => [row.id, accountName(row)]))}
          notify={notify} onRun={(action) => void run(action)} />}
        <AcpCapabilities />
      </div>
    </div>
  );
}
