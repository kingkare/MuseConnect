import { useCallback, useRef, useState, type ComponentProps, type FormEvent, type ReactNode } from "react";
import {
  Activity, ArrowUpRight, Check, ChevronDown, Clock3, Copy, Download, FileText, FolderOpen, KeyRound, Mail,
  MessagesSquare, Network, Plug, RefreshCw, Search, Server, Target, Upload, UserRound,
} from "lucide-react";
import { Badge, Busy, EmptyState, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { Button, ButtonLink, type ButtonLinkProps } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource, type Resource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import type {
  InfoOverview, MuseActivityInfo, MuseConnectorInfo, MuseFileInfo, MuseGoalInfo, MuseMailInfo,
  MuseSearchHit, MuseTaskInfo, SessionId,
} from "@/lib/contracts";
import { channelLabel, sessionTitle, stampLabel } from "@/lib/presentation";

const tabs = [
  { id: "tasks", label: "定时任务" },
  { id: "goals", label: "个人目标" },
  { id: "mail", label: "Muse Mail" },
  { id: "connectors", label: "外部连接器" },
  { id: "activity", label: "云端动态" },
  { id: "files", label: "会话文件" },
  { id: "search", label: "历史搜索" },
] as const;
type InfoTab = typeof tabs[number]["id"];
type Destination = "cookie" | "proxy" | "chat";
type Navigate = (page: Destination) => void;

function ConsoleLink({ page, go, ...props }: Omit<ButtonLinkProps, "href" | "onClick"> & {
  page: Destination; go: Navigate;
}) {
  return <ButtonLink href={`/${page}`} {...props} onClick={(event) => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    go(page);
  }} />;
}

function uptimeLabel(seconds: number) {
  const minutes = Math.floor(seconds / 60);
  if (minutes === 0) return `${Math.floor(seconds)} 秒`;
  const hours = Math.floor(minutes / 60);
  const days = Math.floor(hours / 24);
  if (days) return `${days} 天 ${hours % 24} 小时 ${minutes % 60} 分`;
  return hours ? `${hours} 小时 ${minutes % 60} 分` : `${minutes} 分`;
}

function Metric({ title, icon, children }: { title: string; icon: ReactNode; children: ReactNode }) {
  return (
    <div className="info-kpi">
      <dt>{icon}{title}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function InfoSnapshot({ data, canQuery, go }: { data: InfoOverview; canQuery: boolean; go: Navigate }) {
  const { muse, proxy, media } = data;
  const proxyMode = proxy.proxy_only ? "仅走代理" : proxy.enabled ? "已启用" : "直连";
  const voice = muse.active_voice || media.tts_voice;
  return (
    <section className="info-snapshot" aria-label="运行概况">
      <dl className="panel info-kpi-grid">
        <Metric title="运行状态" icon={<Server size={16} aria-hidden="true" />}>
          <div className="info-kpi-line">
            <span className="info-kpi-value info-version">v{data.version}</span>
            {data.mock_mode && <Badge>Mock</Badge>}
          </div>
          <p className="info-kpi-detail" title={`启动于 ${stampLabel(data.started_at)}`}>已运行 {uptimeLabel(data.uptime_sec)}</p>
        </Metric>
        <Metric title="Muse 账号" icon={<UserRound size={16} aria-hidden="true" />}>
          {canQuery ? <>
            <p className="info-kpi-value info-identity">{muse.identity || muse.vm_id || "—"}</p>
            {muse.identity && muse.vm_id && <p className="info-kpi-detail technical">{muse.vm_id}</p>}
          </> : (
            <ConsoleLink page="cookie" go={go} size="sm" variant="ghost" className="info-inline-link info-kpi-value"
              aria-label="Muse 未认证，打开 Cookie 凭证">
              未认证<ArrowUpRight size={14} aria-hidden="true" />
            </ConsoleLink>
          )}
        </Metric>
        <Metric title="会话与未读" icon={<MessagesSquare size={16} aria-hidden="true" />}>
          <div className="info-kpi-line">
            <span className="info-kpi-value">{canQuery ? muse.session_count : data.active_bindings_count}</span>{" "}
            <span className="info-kpi-detail">{canQuery ? "个会话" : "个频道绑定"}</span>
          </div>
          {canQuery && <p className="info-kpi-detail info-counts">
            <span>{muse.unread_count} 未读</span>
            <span>{data.active_bindings_count} 个频道绑定</span>
          </p>}
        </Metric>
        <Metric title="代理与语音" icon={<Network size={16} aria-hidden="true" />}>
          <ConsoleLink page="proxy" go={go} variant="ghost" size="sm" className="info-inline-link info-kpi-value"
            aria-label={`${proxyMode}，打开网络代理`}>
            {proxyMode}<ArrowUpRight size={14} aria-hidden="true" />
          </ConsoleLink>
          <p className="info-kpi-detail">{voice || "—"}</p>
        </Metric>
      </dl>
      {!!data.channels.length && (
        <ul className="info-channels" aria-label="频道状态">
          {data.channels.map((channel) => (
            <li key={channel.channel} data-state={!channel.enabled ? "disabled" : channel.connected ? "online" : "offline"}>
              <span className="info-channel-dot" aria-hidden="true" />
              <span><b>{channelLabel(channel.channel)}</b> {!channel.enabled ? "未启用" : channel.connected ? "在线" : "离线"}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

const statusLabels: Record<string, [string, ComponentProps<typeof Badge>["tone"]]> = {
  active: ["进行中", "info"],
  pending: ["待处理", "warning"],
  running: ["运行中", "info"],
  paused: ["已暂停", "warning"],
  completed: ["已完成", "success"],
  success: ["成功", "success"],
  succeeded: ["成功", "success"],
  failed: ["失败", "danger"],
  error: ["出错", "danger"],
};

function StatusTag({ value }: { value: string }) {
  const status = statusLabels[value.trim().toLowerCase()];
  return <Badge tone={status?.[1]}>{status?.[0] ?? (value || "—")}</Badge>;
}

function InfoTime({ value }: { value: string }) {
  return value ? <time dateTime={value}>{stampLabel(value)}</time> : <span>—</span>;
}

function InfoResults<T>({ resource, name, progress, children }: {
  resource: Pick<Resource<T>, "data" | "error" | "loading" | "refresh">;
  name: string; progress?: string; children: (data: T) => ReactNode;
}) {
  const { data, error, loading, refresh } = resource;
  return <>
    {!!error && <Trouble retry={() => void refresh()}>{errorText(error, `读取${name}失败。`)}</Trouble>}
    {data === undefined
      ? !error && <Busy>{progress ?? `正在读取${name}`}</Busy>
      : <div aria-busy={loading}>{children(data)}</div>}
  </>;
}

function TaskCards({ items }: { items: MuseTaskInfo[] }) {
  if (!items.length) return <EmptyState icon={<Clock3 size={22} />} title="暂无定时任务" />;
  return (
    <ul className="info-list info-card-grid">
      {items.map((task) => (
        <li className="panel info-card" key={task.task_id}>
          <div className="info-card-head">
            <h2>{task.title}</h2>
            <Badge tone={task.paused ? "warning" : !task.enabled ? "neutral" : "success"}>
              {task.paused ? "已暂停" : !task.enabled ? "已停用" : "运行中"}
            </Badge>
          </div>
          {task.schedule && <code className="info-schedule technical">{task.schedule}</code>}
          <dl className="info-task-times">
            <div><dt>下次运行</dt><dd><InfoTime value={task.next_run_at} /></dd></div>
            <div><dt>上次结果</dt><dd>
              {task.last_status ? <StatusTag value={task.last_status} /> : <span className="data-subtle">—</span>}
            </dd></div>
          </dl>
        </li>
      ))}
    </ul>
  );
}

function GoalCards({ items }: { items: MuseGoalInfo[] }) {
  if (!items.length) return <EmptyState icon={<Target size={22} />} title="暂无个人目标" />;
  return (
    <ul className="info-list info-card-grid">
      {items.map((goal) => (
        <li className="panel info-card" key={goal.goal_id}>
          <div className="info-card-head"><h2>{goal.title}</h2><StatusTag value={goal.status} /></div>
          {goal.summary && <p className="info-detail">{goal.summary}</p>}
        </li>
      ))}
    </ul>
  );
}

function MailInbox({ mail }: { mail: MuseMailInfo }) {
  if (!mail.available) {
    return <EmptyState icon={<Mail size={22} />} title={mail.note || "当前 Muse 账号未开通 Muse Mail"} />;
  }
  return (
    <>
      {mail.address && <div className="info-toolbar">
        <span className="info-mailbox"><Mail size={15} aria-hidden="true" />{mail.address}</span>
      </div>}
      {mail.threads.length ? (
        <ul className="panel info-list info-record-list" aria-label="邮件会话">
          {mail.threads.map((thread) => (
            <li className="info-mail-row" key={thread.thread_id} data-unread={thread.unread}>
              <span className="info-mail-dot" aria-hidden="true" />
              <div className="info-record">
                <h2>{thread.subject || "（无主题）"}{thread.unread && <span className="sr-only">，未读</span>}</h2>
                {thread.sender && <p className="info-mail-sender">{thread.sender}</p>}
                {thread.snippet && <p className="info-detail">{thread.snippet}</p>}
              </div>
              {thread.updated_at && <InfoTime value={thread.updated_at} />}
            </li>
          ))}
        </ul>
      ) : <EmptyState icon={<Mail size={22} />} title="暂无邮件" />}
    </>
  );
}

function ConnectorCards({ items, connectedOnly }: { items: MuseConnectorInfo[]; connectedOnly: boolean }) {
  if (!items.length) return <EmptyState icon={<Plug size={22} />}
    title={connectedOnly ? "暂无已连接的连接器" : "暂无外部连接器"} />;
  return (
    <ul className="info-list info-card-grid">
      {items.map((item) => {
        const connected = item.state.toLowerCase() === "connected";
        return (
          <li className="panel info-card" key={item.connector_id}>
            <div className="info-card-head">
              <h2>{item.name}</h2>
              <Badge tone={connected ? "success" : "neutral"}>{connected ? "已连接" : "未连接"}</Badge>
            </div>
            {item.description && <p className="info-detail">{item.description}</p>}
          </li>
        );
      })}
    </ul>
  );
}

function ActivityTimeline({ items }: { items: MuseActivityInfo[] }) {
  if (!items.length) return <EmptyState icon={<Activity size={22} />} title="暂无云端动态" />;
  return (
    <ol className="panel info-list info-record-list info-timeline">
      {items.map((item, index) => (
        <li key={item.activity_id || `${item.created_at}:${index}`}>
          <div className="info-record-head">
            <div className="info-record-title"><h2>{item.title}</h2><StatusTag value={item.status} /></div>
            {item.created_at && <InfoTime value={item.created_at} />}
          </div>
          {item.detail && <p className="info-detail">{item.detail}</p>}
        </li>
      ))}
    </ol>
  );
}

const fileKinds = { image: "图片", file: "文件", voice: "语音", audio: "音频", video: "视频" };

function FileAction({ file, api }: { file: MuseFileInfo; api: ConsoleApi }) {
  if (!file.url) return null;
  const mediaUrl = api.mediaUrl(file.url);
  if (mediaUrl) {
    return <ButtonLink href={mediaUrl} download={file.filename} rel="noreferrer" aria-label={`下载 ${file.filename}`}
      size="sm" variant="outline" className="action-button">
      <Download size={14} aria-hidden="true" />下载
    </ButtonLink>;
  }
  let url: URL;
  try { url = new URL(file.url, location.origin); } catch { return null; }
  if (url.protocol !== "https:" && url.protocol !== "http:") return null;
  return <ButtonLink href={url.href} target="_blank" rel="noreferrer" aria-label={`打开 ${file.filename}`}
    size="sm" variant="outline" className="action-button">
    打开<ArrowUpRight size={14} aria-hidden="true" />
  </ButtonLink>;
}

function CopyRefButton({ sourceRef }: { sourceRef: string }) {
  const [copied, setCopied] = useState(false);
  if (!sourceRef) return null;
  async function copy() {
    try {
      await navigator.clipboard.writeText(sourceRef);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      /* clipboard may be unavailable in non-HTTPS contexts */
    }
  }
  return (
    <Button size="sm" variant="ghost" className="action-button" onClick={() => void copy()}
      aria-label={`复制路径 ${sourceRef}`} title={sourceRef}>
      {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      {copied ? "已复制" : "复制路径"}
    </Button>
  );
}

function SessionFiles({ items, api }: { items: MuseFileInfo[]; api: ConsoleApi }) {
  if (!items.length) return <EmptyState icon={<FolderOpen size={22} />} title="此会话暂无文件">可点击上方「上传文件」直接上传到 Muse 工作区。</EmptyState>;
  return (
    <ul className="panel info-list info-record-list">
      {items.map((file, index) => (
        <li className="info-file-row" key={`${file.seq}:${file.source_ref || file.filename}:${index}`}>
          <span className="icon-tile info-file-icon"><FileText size={17} aria-hidden="true" /></span>
          <div className="info-record">
            <h2>{file.filename}</h2>
            <div className="info-file-meta">
              <Badge>{fileKinds[file.kind]}</Badge>
              {file.seq > 0
                ? <span className="technical">#{file.seq}</span>
                : <span className="technical" title={file.source_ref}>{file.source_ref || "工作区已上传"}</span>}
            </div>
          </div>
          <div className="info-file-actions">
            <CopyRefButton sourceRef={file.source_ref} />
            <FileAction file={file} api={api} />
          </div>
        </li>
      ))}
    </ul>
  );
}

function SearchMatches({ hits, query, go }: { hits: MuseSearchHit[]; query: string; go: Navigate }) {
  if (!hits.length) return <EmptyState icon={<Search size={22} />} title="未找到匹配消息">“{query}”</EmptyState>;
  const match = new RegExp(`(${query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "giu");
  return (
    <>
      <div className="info-toolbar info-search-summary">
        <p role="status">“{query}” <span aria-hidden="true">·</span> <b>{hits.length}</b> 条结果</p>
        <ConsoleLink page="chat" go={go} size="sm" variant="ghost" className="action-button">
          打开对话台<ArrowUpRight size={14} aria-hidden="true" />
        </ConsoleLink>
      </div>
      <ul className="info-list info-search-results">
        {hits.map((hit, index) => {
          const title = hit.session_title || (hit.session_id === null ? "主对话" : "未命名对话");
          return (
            <li className="panel info-card" key={`${hit.session_id}:${hit.seq}:${index}`}>
              <div className="info-record-head">
                <div className="info-record-title">
                  <span className="info-session-badge" title={title}>{title}</span>
                  <span className="info-role">{hit.role === "user" ? "你" : hit.role === "assistant" ? "Muse"
                    : hit.role === "system" ? "系统" : hit.role || "—"}</span>
                </div>
                {hit.created_at && <InfoTime value={hit.created_at} />}
              </div>
              <p className="info-snippet">
                {hit.snippet.trim().split(match).map((text, part) => part % 2 ? <mark key={part}>{text}</mark> : text)}
              </p>
            </li>
          );
        })}
      </ul>
    </>
  );
}

export function InfoPage({ api, go, notify }: { api: ConsoleApi; go: Navigate; notify?: Notify }) {
  const overview = useResource(api.infoOverview);
  const [tab, setTab] = useState<InfoTab>("tasks");
  const [visited, setVisited] = useState(() => new Set<InfoTab>(["tasks"]));
  const [connectedOnly, setConnectedOnly] = useState(true);
  const [fileSession, setFileSession] = useState<SessionId>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState("");
  const [uploadedFiles, setUploadedFiles] = useState<MuseFileInfo[]>([]);
  const filePicker = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useState("");
  const [query, setQuery] = useState("");
  const [searchError, setSearchError] = useState("");
  const searchField = useRef<HTMLInputElement>(null);
  const data = overview.data;
  const canQuery = !!data && (data.mock_mode || data.gateway.authenticated);
  const enabled = (id: InfoTab) => canQuery && visited.has(id);

  const tasks = useResource(api.infoTasks, enabled("tasks"));
  const goals = useResource(api.infoGoals, enabled("goals"));
  const mail = useResource(useCallback((signal: AbortSignal) => api.infoMail(undefined, signal), [api]), enabled("mail"));
  const connectors = useResource(useCallback(async (signal: AbortSignal) => ({
    connectedOnly, items: await api.infoConnectors(connectedOnly, signal),
  }), [api, connectedOnly]), enabled("connectors"));
  const activity = useResource(useCallback((signal: AbortSignal) => api.infoActivity(undefined, signal), [api]), enabled("activity"));
  const sessions = useResource(api.chats, enabled("files"));
  const files = useResource(useCallback((signal: AbortSignal) => api.infoFiles(fileSession, undefined, signal), [api, fileSession]),
    enabled("files"));
  const search = useResource(useCallback((signal: AbortSignal) => api.infoSearch(query, null, undefined, signal), [api, query]),
    enabled("search") && !!query);
  const active = { tasks, goals, mail, connectors, activity, files, search }[tab];
  const busy = overview.loading || active.loading || (tab === "files" && sessions.loading);

  function selectTab(next: InfoTab) {
    setTab(next);
    setVisited((previous) => previous.has(next) ? previous : new Set(previous).add(next));
  }

  function refresh() {
    void overview.refresh();
    if (!canQuery) return;
    void active.refresh();
    if (tab === "files") void sessions.refresh();
  }

  async function handleUploadFiles(selected: File[]) {
    if (!selected.length || uploading) return;
    setUploading(true);
    setUploadError("");
    try {
      const { files: added } = await api.uploadFiles(selected);
      setUploadedFiles((previous) => {
        const seen = new Set(added.map((item) => item.source_ref || item.filename));
        return [...added, ...previous.filter((item) => !seen.has(item.source_ref || item.filename))];
      });
      notify?.({
        title: `已上传 ${added.length} 个文件到 Muse 工作区`,
        description: added.map((item) => item.filename).slice(0, 3).join("、"),
        status: "success",
      });
      void files.refresh();
    } catch (error) {
      setUploadError(errorText(error, "上传文件失败，请稍后重试。"));
    } finally {
      setUploading(false);
    }
  }

  function submitSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const keyword = draft.trim();
    if (!keyword) {
      setSearchError("请输入搜索关键词。");
      searchField.current?.focus();
      return;
    }
    setSearchError("");
    if (keyword !== query) setQuery(keyword);
    else if (!search.loading) void search.refresh();
  }

  function renderActiveTab() {
    switch (tab) {
      case "tasks":
        return <InfoResults resource={tasks} name="定时任务">{(items) => <TaskCards items={items} />}</InfoResults>;
      case "goals":
        return <InfoResults resource={goals} name="个人目标">{(items) => <GoalCards items={items} />}</InfoResults>;
      case "mail":
        return <InfoResults resource={mail} name="Muse Mail">{(inbox) => <MailInbox mail={inbox} />}</InfoResults>;
      case "connectors": {
        const result = connectors.data?.connectedOnly === connectedOnly ? connectors.data : undefined;
        return <>
          <div className="info-toolbar">
            <div className="info-toggle" role="group" aria-label="连接器筛选">
              <Button size="sm" variant="ghost" aria-pressed={connectedOnly}
                onClick={() => setConnectedOnly(true)}>仅看已连接</Button>
              <Button size="sm" variant="ghost" aria-pressed={!connectedOnly}
                onClick={() => setConnectedOnly(false)}>显示全部</Button>
            </div>
          </div>
          <InfoResults resource={{ ...connectors, data: result }} name="外部连接器">
            {({ items }) => <ConnectorCards items={items} connectedOnly={connectedOnly} />}
          </InfoResults>
        </>;
      }
      case "activity":
        return <InfoResults resource={activity} name="云端动态">{(items) => <ActivityTimeline items={items} />}</InfoResults>;
      case "files": {
        const result = files.data?.session_id === fileSession ? files.data : undefined;
        return <>
          <div className="info-toolbar info-files-toolbar">
            <label className="info-session-picker">
              <span>会话</span>
              <span className="info-select">
                <select value={fileSession ?? ""} onChange={(event) => setFileSession(event.target.value || null)}
                  disabled={!sessions.data}>
                  <option value="">主对话</option>
                  {sessions.data?.map((session) => !session.is_main && session.session_id !== null && (
                    <option key={session.session_id} value={session.session_id}>
                      {sessionTitle(session)}{session.archived ? "（已归档）" : ""}
                    </option>
                  ))}
                </select>
                <ChevronDown size={14} aria-hidden="true" />
              </span>
            </label>
            <input ref={filePicker} type="file" multiple hidden aria-label="上传文件到 Muse 工作区"
              onChange={(event) => {
                const picked = Array.from(event.currentTarget.files ?? []);
                event.currentTarget.value = "";
                if (picked.length) void handleUploadFiles(picked);
              }} />
            <Button size="sm" variant="outline" className="action-button info-upload-btn"
              disabled={uploading} aria-busy={uploading} onClick={() => filePicker.current?.click()}>
              <Upload size={14} aria-hidden="true" />
              {uploading ? "正在上传…" : "上传文件"}
            </Button>
          </div>
          {uploadError && <Trouble>{uploadError}</Trouble>}
          {!!sessions.error && <Trouble retry={() => void sessions.refresh()}>
            {errorText(sessions.error, "读取会话列表失败。")}
          </Trouble>}
          <InfoResults resource={{ ...files, data: result }} name="会话文件">
            {({ files: items }) => {
              const existingRefs = new Set(items.map((item) => item.source_ref).filter(Boolean));
              const merged = [
                ...uploadedFiles.filter((item) => !item.source_ref || !existingRefs.has(item.source_ref)),
                ...items,
              ];
              return <SessionFiles items={merged} api={api} />;
            }}
          </InfoResults>
        </>;
      }
      case "search": {
        const result = search.data?.query === query ? search.data : undefined;
        return <>
          <form className="info-search-bar" role="search" onSubmit={submitSearch} noValidate>
            <Input ref={searchField} type="search" aria-label="搜索关键词" placeholder="搜索对话内容"
              autoComplete="off" required value={draft} error={searchError}
              leftIcon={<Search size={16} aria-hidden="true" />} classNames={{ field: "info-search-field" }}
              onChange={(value) => { setDraft(value); setSearchError(""); }} />
            <Button type="submit" className="action-button" disabled={search.loading && draft.trim() === query}>搜索</Button>
          </form>
          {query && <InfoResults resource={{ ...search, data: result }} name="搜索结果" progress="正在搜索">
            {(matches) => <SearchMatches hits={matches.hits} query={matches.query} go={go} />}
          </InfoResults>}
        </>;
      }
    }
  }

  return (
    <div className="page info-page">
      <PageHeading title="信息查询">
        <Button size="sm" variant="outline" className="action-button" onClick={refresh} disabled={busy} aria-busy={busy}>
          <RefreshCw size={15} aria-hidden="true" className={busy ? "motion-safe:animate-spin" : ""} />刷新
        </Button>
      </PageHeading>
      {!!overview.error && <Trouble retry={() => void overview.refresh()}>
        {overview.error instanceof ApiError && overview.error.status === 404
          ? "当前服务尚未提供信息查询接口。" : errorText(overview.error, "读取信息概况失败。")}
      </Trouble>}
      {!data && overview.loading && <Busy>正在读取信息概况</Busy>}
      {data && !canQuery && (
        <aside className="info-auth" aria-label="Muse 认证">
          <KeyRound size={18} aria-hidden="true" />
          <span>Muse 尚未认证</span>
          <ConsoleLink page="cookie" go={go} size="sm" variant="outline" className="action-button">
            前往配置 Cookie<ArrowUpRight size={14} aria-hidden="true" />
          </ConsoleLink>
        </aside>
      )}
      {data && <InfoSnapshot data={data} canQuery={canQuery} go={go} />}
      {canQuery && (
        <Tabs value={tab} onValueChange={selectTab} variant="segment" className="view-tabs info-tabs"
          labels={{ scrollLeft: "向左浏览查询分类", scrollRight: "向右浏览查询分类" }}>
          <TabsList aria-label="查询分类" wrapperClassName="info-tab-scroll" className="info-tab-track">
            {tabs.map(({ id, label }) => <TabsTrigger key={id} value={id} className="info-tab">{label}</TabsTrigger>)}
          </TabsList>
          {tabs.map(({ id }) => (
            <TabsContent className="info-tab-body" value={id} key={id}>
              {id === tab && renderActiveTab()}
            </TabsContent>
          ))}
        </Tabs>
      )}
    </div>
  );
}
