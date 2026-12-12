import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ComponentProps, type FormEvent, type ReactNode } from "react";
import {
  Activity, ArrowUpRight, BookOpenText, Check, Clock3, Copy, Download, FileText, FolderOpen, KeyRound, Mail,
  MessagesSquare, Network, Plug, RefreshCw, Search, Server, Target, Upload, UserRound,
} from "lucide-react";
import { Badge, Busy, EmptyState, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { writeClipboard } from "@/components/console/copy";
import { ConsoleSelect } from "@/components/console/select";
import { Button, ButtonLink, type ButtonLinkProps } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { sessionKey } from "@/hooks/use-live-activity";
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
type Destination = "cookie" | "proxy";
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

function CopyValue({ text, path = false }: { text: string; path?: boolean }) {
  const [result, setResult] = useState<"done" | "failed">();
  useEffect(() => {
    if (!result) return;
    const timer = window.setTimeout(() => setResult(undefined), 1800);
    return () => clearTimeout(timer);
  }, [result]);
  async function copy() {
    try {
      await writeClipboard(text);
      setResult("done");
    } catch {
      setResult("failed");
    }
  }
  return (
    <Button size="sm" variant={path ? "ghost" : "outline"} className="action-button" onClick={() => void copy()}
      aria-label={path ? `复制路径 ${text}` : undefined} title={path ? text : undefined}>
      {result === "done" ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      <span aria-live="polite">{result === "done" ? "已复制" : result === "failed" ? "复制失败，重试" : path ? "复制路径" : "复制原文"}</span>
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
            {file.source_ref && <CopyValue text={file.source_ref} path />}
            <FileAction file={file} api={api} />
          </div>
        </li>
      ))}
    </ul>
  );
}

export type HistorySearch = { scope: string; query: string; limit: number };

function speaker(role: string) {
  return role === "user" ? "你" : role === "assistant" ? "Muse" : role === "system" ? "系统" : role || "—";
}

function excerpt(text: string, match: RegExp) {
  if (text.length <= 180) return text;
  const start = Math.max(0, Math.min(text.search(match) - 60, text.length - 180));
  return (start ? "…" : "") + text.slice(start, start + 180) + (start + 180 < text.length ? "…" : "");
}

function MessageContext({ hit, api, match, openChat }: {
  hit: MuseSearchHit; api: ConsoleApi; match: RegExp; openChat: (id: SessionId) => void;
}) {
  // The cursor is exclusive. Reserve room for up to three events after the match.
  const context = useResource(useCallback((signal: AbortSignal) =>
    api.messages(hit.session_id, signal, { beforeSeq: hit.seq + 4, limit: 7 }), [api, hit.session_id, hit.seq]));
  const target = useRef<HTMLLIElement>(null);
  const rows = context.data ?? [];
  const index = rows.findIndex((item) => item.seq === hit.seq && item.session_id === hit.session_id);
  useLayoutEffect(() => {
    const row = target.current;
    if (!row?.parentElement) return;
    const tall = row.clientHeight > row.parentElement.clientHeight;
    const keyword = tall && row.querySelector("mark");
    if (keyword) keyword.scrollIntoView({ block: "center" });
    else row.scrollIntoView({ block: tall ? "start" : "center" });
  }, [context.data]);
  if (context.error) return <Trouble retry={() => void context.refresh()}>{errorText(context.error, "读取原文失败。")}</Trouble>;
  if (!context.data) return <Busy>正在读取消息</Busy>;
  if (index < 0) return <Trouble retry={() => void context.refresh()}>未找到这条消息，请重新搜索。</Trouble>;
  const text = rows[index].text;
  const keyword = text.matchAll(match).next().value;
  return <>
    <ol className="context-messages">
      {rows.slice(Math.max(0, index - 3), index + 4).map((item) => {
        const matched = item === rows[index];
        return <li key={item.seq} aria-current={matched || undefined} ref={matched ? target : undefined}>
          <div className="info-record-head">
            <strong>{speaker(item.role)}{item.is_commentary && " · 过程"}</strong>
            <InfoTime value={item.created_at} />
          </div>
          {item.text && <p>{matched && keyword
            ? <>{text.slice(0, keyword.index)}<mark>{keyword[0]}</mark>{text.slice(keyword.index + keyword[0].length)}</>
            : item.text}</p>}
          {item.attachments.map((file, i) => <span className="context-file" key={i}><FileText size={14} />{file.filename}</span>)}
        </li>;
      })}
    </ol>
    <div className="context-actions">
      {text && <CopyValue text={text} />}
      <Button onClick={() => openChat(hit.session_id)}>进入对话<ArrowUpRight size={16} /></Button>
    </div>
  </>;
}

function SearchMatches({ hits, query, api, openChat, more, loading, onMore }: {
  api: ConsoleApi; openChat: (id: SessionId) => void;
  hits: MuseSearchHit[]; query: string; more: boolean; loading: boolean; onMore: () => void;
}) {
  if (!hits.length) return <EmptyState icon={<Search size={22} />} title="未找到匹配消息">“{query}”</EmptyState>;
  const match = new RegExp(`(${query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "giu");
  return (
    <>
      <div className="info-toolbar info-search-summary">
        <p role="status">“{query}” <span aria-hidden="true">·</span> 已显示 <b>{hits.length}</b> 条</p>
      </div>
      <ul className="info-list info-search-results">
        {hits.map((hit, index) => {
          const title = hit.session_id === null ? "主对话" : hit.session_title || "未命名对话";
          return (
            <li className="panel info-card" key={`${hit.session_id}:${hit.seq}:${index}`}>
              <div className="info-record-head">
                <div className="info-record-title">
                  <span className="info-session-badge" title={title}>{title}</span>
                  <span className="info-role">{speaker(hit.role)}</span>
                </div>
                {hit.created_at && <InfoTime value={hit.created_at} />}
              </div>
              <p className="info-snippet">
                {excerpt(hit.snippet.trim(), match).split(match).map((text, part) => part % 2 ? <mark key={part}>{text}</mark> : text)}
              </p>
              <div className="search-hit-actions">
                {hit.seq > 0 && <Sheet>
                  <SheetTrigger asChild>
                    <Button size="sm" variant="ghost"><BookOpenText size={15} />查看原文</Button>
                  </SheetTrigger>
                  <SheetContent className="context-sheet" aria-describedby={undefined}>
                    <SheetTitle>{title}</SheetTitle>
                    <MessageContext hit={hit} api={api} match={match} openChat={openChat} />
                  </SheetContent>
                </Sheet>}
                <Button size="sm" variant="ghost" onClick={() => openChat(hit.session_id)}>
                  进入对话<ArrowUpRight size={15} />
                </Button>
              </div>
            </li>
          );
        })}
      </ul>
      {more && <Button size="sm" variant="outline" className="search-more" disabled={loading} onClick={onMore}>
        {loading ? "正在加载…" : "显示更多结果"}
      </Button>}
    </>
  );
}

export function InfoPage({ api, go, notify, openChat, initialSearch, sessionRevision }: {
  api: ConsoleApi; go: Navigate; notify: Notify; initialSearch?: HistorySearch; sessionRevision: number;
  openChat: (id: SessionId, search: HistorySearch) => void;
}) {
  const overview = useResource(api.infoOverview);
  const [tab, setTab] = useState<InfoTab>(initialSearch ? "search" : "tasks");
  const [visited, setVisited] = useState(() => new Set<InfoTab>([tab]));
  const [connectedOnly, setConnectedOnly] = useState(true);
  const [fileKey, setFileKey] = useState(sessionKey(null));
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState("");
  const [uploadedFiles, setUploadedFiles] = useState<MuseFileInfo[]>([]);
  const filePicker = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useState(initialSearch?.query ?? "");
  const [query, setQuery] = useState(initialSearch?.query ?? "");
  const [searchKey, setSearchKey] = useState(initialSearch?.scope ?? "all");
  const [searchLimit, setSearchLimit] = useState(initialSearch?.limit ?? 15);
  const [searchError, setSearchError] = useState("");
  const searchField = useRef<HTMLInputElement>(null);
  const data = overview.data;
  const canQuery = !!data && (data.mock_mode || data.gateway.authenticated);
  useLayoutEffect(() => {
    if (tab !== "search" || !canQuery || !initialSearch) return;
    const input = searchField.current;
    if (window.matchMedia("(pointer: fine)").matches) input?.focus({ preventScroll: true });
    input?.form?.scrollIntoView({ block: "nearest" });
  }, [tab, canQuery, initialSearch]);
  const enabled = (id: InfoTab) => canQuery && visited.has(id);

  const tasks = useResource(api.infoTasks, enabled("tasks"));
  const goals = useResource(api.infoGoals, enabled("goals"));
  const mail = useResource(useCallback((signal: AbortSignal) => api.infoMail(undefined, signal), [api]), enabled("mail"));
  const connectors = useResource(useCallback(async (signal: AbortSignal) => ({
    connectedOnly, items: await api.infoConnectors(connectedOnly, signal),
  }), [api, connectedOnly]), enabled("connectors"));
  const activity = useResource(useCallback((signal: AbortSignal) => api.infoActivity(undefined, signal), [api]), enabled("activity"));
  const sessions = useResource(useCallback((signal: AbortSignal) => api.chats(signal), [api, sessionRevision]),
    enabled("files") || enabled("search"));
  const sideSessions = sessions.data?.filter((session) => !session.is_main && session.session_id !== null) ?? [];
  const sessionOptions = sideSessions.map((session) => [
    sessionKey(session.session_id), sessionTitle(session) + (session.archived ? "（已归档）" : ""),
  ] as const);
  const fileSession = sideSessions.find((session) => sessionKey(session.session_id) === fileKey)?.session_id ?? null;
  // After an upload, refresh the currently selected session, even if it changed in flight.
  const files = useResource(useCallback((signal: AbortSignal) => api.infoFiles(fileSession, undefined, signal),
    [api, fileSession, uploadedFiles]), enabled("files"));
  const searchSession = searchKey === "all" ? null : sideSessions.find((session) => sessionKey(session.session_id) === searchKey)?.session_id;
  const search = useResource(useCallback(async (signal: AbortSignal) => {
    const result = await api.infoSearch(query, searchSession, Math.min(searchLimit + 1, 50), signal);
    return { ...result, limit: searchLimit };
  }, [api, query, searchSession, searchLimit]), enabled("search") && !!query && searchSession !== undefined);
  const active = { tasks, goals, mail, connectors, activity, files, search }[tab];
  const busy = overview.loading || active.loading || ((tab === "files" || tab === "search") && sessions.loading);

  function selectTab(next: InfoTab) {
    setTab(next);
    setVisited((previous) => previous.has(next) ? previous : new Set(previous).add(next));
  }

  function refresh() {
    void overview.refresh();
    if (!canQuery) return;
    void active.refresh();
    if (tab === "files" || tab === "search") void sessions.refresh();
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
      notify({
        title: `已上传 ${added.length} 个文件到 Muse 工作区`,
        description: added.map((item) => item.filename).slice(0, 3).join("、"),
        status: "success",
      });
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
    if (keyword !== query) { setSearchLimit(15); setQuery(keyword); }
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
            <ConsoleSelect label="会话" value={sessionKey(fileSession)} onChange={setFileKey}
              disabled={!sessions.data} options={[[sessionKey(null), "主对话"], ...sessionOptions]} />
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
        const result = search.data?.query === query && search.data.session_id === searchSession ? search.data : undefined;
        return <>
          <form className="info-search-bar" role="search" onSubmit={submitSearch} noValidate>
            <ConsoleSelect label="搜索范围" value={searchKey} disabled={!sessions.data}
              options={[["all", "全部对话"], ...sessionOptions]}
              onChange={(next) => { setSearchKey(next); setSearchLimit(15); }} />
            <Input ref={searchField} type="search" label="搜索关键词" placeholder="搜索对话内容"
              autoComplete="off" required value={draft} error={searchError}
              leftIcon={<Search size={16} aria-hidden="true" />} classNames={{ field: "info-search-field" }}
              onChange={(value) => { setDraft(value); setSearchError(""); if (!value) setQuery(""); }} />
            <Button type="submit" className="action-button" disabled={searchSession === undefined || search.loading && draft.trim() === query}>搜索</Button>
          </form>
          {!!sessions.error && <Trouble retry={() => void sessions.refresh()}>读取对话列表失败。</Trouble>}
          {sessions.data && searchSession === undefined && <Trouble>该对话已不在列表中，请重新选择搜索范围。</Trouble>}
          {query && searchSession !== undefined && <InfoResults resource={{ ...search, data: result }} name="搜索结果" progress="正在搜索">
            {(matches) => <SearchMatches api={api} query={matches.query}
              openChat={(id) => openChat(id, { scope: searchKey, query, limit: matches.limit })}
              hits={matches.hits.slice(0, matches.limit)} more={matches.hits.length > matches.limit}
              loading={search.loading} onMore={() => search.error ? void search.refresh() : setSearchLimit(Math.min(50, matches.limit + 15))} />}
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
