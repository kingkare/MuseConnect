import {
  useEffect, useLayoutEffect, useMemo, useRef, useState,
  type ClipboardEvent, type DragEvent, type FormEvent, type MouseEvent, type ReactNode,
} from "react";
import {
  AtSign, Check, ChevronDown, ChevronRight, Download, FileText, ImageIcon, MessageSquare,
  Paperclip, Plus, RefreshCw, Upload, X,
} from "lucide-react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { AISidebar, type SidebarResource } from "@/components/agents/ai-sidebar";
import { ThinkingShimmer } from "@/components/agents/loading-states/thinking-shimmer";
import { MessageBubble, MessageBubbleContent } from "@/components/agents/message-bubble";
import { PromptInput } from "@/components/agents/prompt-input";
import { Busy, EmptyState, Mark, Trouble, type Notify } from "@/components/console/primitives";
import { Button } from "@/components/motion/button/base";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { sessionKey, type useLiveActivity } from "@/hooks/use-live-activity";
import { useResource, type Resource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import { normalizeChatMarkdown } from "@/lib/chat-markdown";
import type { Attachment, MuseChoiceGroup, MuseMessage, MuseReply, MuseSession, SessionId } from "@/lib/contracts";
import { dayLabel, fileSize, sessionTitle, stampLabel, timeLabel } from "@/lib/presentation";
import { cn } from "@/lib/utils";

type Draft = { text: string; files: File[] };
type Turn = { id: number; draft: Draft; createdAt: string };
const emptyDraft: Draft = { text: "", files: [] };
const sideGroup = "side-chats";

function messageKey(message: MuseMessage) {
  return message.message_id || `${message.seq}:${message.role}:${message.created_at}`;
}

function toOutgoing(turn: Turn, sessionId: SessionId): MuseMessage {
  return {
    session_id: sessionId, message_id: `local-${turn.id}`, seq: 0, role: "user",
    text: turn.draft.text, is_commentary: false, created_at: turn.createdAt,
    attachments: turn.draft.files.map((file) => ({
      filename: file.name, mime_type: file.type, kind: file.type.startsWith("image/") ? "image" : "file", size_bytes: file.size,
    })),
  };
}

function replyMessages(reply: MuseReply, outgoing: MuseMessage) {
  const items = [...reply.messages];
  if (!items.some((item) => item.role === "user")) items.unshift(outgoing);
  let lastAnswer = items.length - 1;
  while (lastAnswer >= 0 && (items[lastAnswer].role !== "assistant" || items[lastAnswer].is_commentary)) lastAnswer--;
  if (lastAnswer === -1 && (reply.text || reply.attachments.length || reply.choices?.length)) {
    items.push({
      session_id: reply.session_id, message_id: `reply-${outgoing.message_id}`, seq: reply.last_seq,
      role: "assistant", text: reply.text, attachments: reply.attachments, choices: reply.choices ?? [],
      is_commentary: false, created_at: new Date().toISOString(),
    });
  } else if (lastAnswer >= 0 && (reply.attachments.length || reply.choices?.length)) {
    const item = items[lastAnswer];
    const attachments = [...item.attachments];
    const primaryAttachments = items.flatMap((message) => message.attachments);
    attachments.push(...reply.attachments.filter((file) => !primaryAttachments.some(
      (existing) => existing.filename === file.filename && existing.url === file.url,
    )));
    const choices = item.choices?.length ? item.choices : (reply.choices ?? []);
    items[lastAnswer] = { ...item, attachments, choices };
  }
  return items;
}

function AttachmentLink({ attachment, api }: { attachment: Attachment; api: ConsoleApi }) {
  const [previewFailed, setPreviewFailed] = useState(false);
  const [downloadState, setDownloadState] = useState<"idle" | "pending" | "error">("idle");
  const url = api.mediaUrl(attachment.url);
  const image = attachment.kind === "image";
  const Icon = image ? ImageIcon : FileText;

  async function download(event: MouseEvent<HTMLAnchorElement>) {
    if (!url || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    // If the stored basename differs, Content-Disposition would otherwise
    // override the link's filename (for example, UUID-named uploads).
    if (new URL(url, location.origin).pathname.endsWith("/" + encodeURIComponent(attachment.filename))) return;
    event.preventDefault();
    if (downloadState === "pending") return;
    setDownloadState("pending");
    try {
      await api.downloadMedia(url, attachment.filename);
      setDownloadState("idle");
    } catch {
      setDownloadState("error");
    }
  }

  const label = (
    <>
      <Icon size={16} aria-hidden="true" />
      <span>{attachment.filename}</span>
      {attachment.size_bytes != null && <small>{fileSize(attachment.size_bytes)}</small>}
      {url && <Download size={14} aria-hidden="true" />}
    </>
  );
  return (
    <div className="message-attachment">
      {image && url && !previewFailed && <a href={url} target="_blank" rel="noreferrer"
        className="preview-image" aria-label={`预览 ${attachment.filename}`}>
        <img src={url} alt={attachment.filename} referrerPolicy="no-referrer" onError={() => setPreviewFailed(true)} />
      </a>}
      {url ? <a className="attachment-chip" href={url} download={attachment.filename} rel="noreferrer"
        aria-label={`下载 ${attachment.filename}`} aria-busy={downloadState === "pending"}
        onClick={(event) => void download(event)}>{label}</a> : <span className="attachment-chip">{label}</span>}
      {downloadState === "pending" && <span className="commentary-label" role="status">正在准备下载</span>}
      {downloadState === "error" && <span className="field-error" role="alert">下载失败，请重试。</span>}
    </div>
  );
}

function MessageChoices({
  choices, onPick, disabled,
}: {
  choices: MuseChoiceGroup[];
  onPick?: (option: string) => void;
  disabled?: boolean;
}) {
  const [picked, setPicked] = useState<Record<string, string>>({});
  if (!choices.length) return null;
  return (
    <div className="message-choices" role="group" aria-label="快捷选项">
      {choices.map((group, groupIndex) => {
        const groupId = group.widget_id || `group-${groupIndex}`;
        const chosen = group.selected ?? picked[groupId] ?? null;
        return (
          <div key={groupId} className="choice-group">
            {group.options.map((option, optionIndex) => {
              const selected = chosen === option;
              return (
                <button
                  key={`${groupId}-${optionIndex}`}
                  type="button"
                  className={cn("choice-option", selected && "is-selected", chosen && !selected && "is-dimmed")}
                  disabled={disabled || !!chosen || !onPick}
                  aria-pressed={selected}
                  onClick={() => {
                    if (chosen || disabled || !onPick) return;
                    setPicked((prev) => ({ ...prev, [groupId]: option }));
                    onPick(option);
                  }}
                >
                  <span className="choice-option-text">{option}</span>
                  {selected && <Check size={15} className="choice-option-check" aria-hidden="true" />}
                </button>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}

function Message({
  item, api, optimistic, onPickChoice, sending,
}: {
  item: MuseMessage;
  api: ConsoleApi;
  optimistic?: boolean;
  onPickChoice?: (option: string) => void;
  sending?: boolean;
}) {
  const own = item.role === "user";
  const name = own ? "你" : item.role === "assistant" ? "Muse" : "系统";
  const mediaUrl = api.mediaUrl;
  const choices = item.choices ?? [];
  return (
    <article className={cn("chat-message", own && "chat-message-own", item.is_commentary && "chat-commentary")}>
      {!own && (item.role === "assistant" ? <Mark className="message-avatar" /> : <span className="system-avatar"><AtSign size={16} /></span>)}
      <div className="message-main">
        <div className="message-meta">
          <span>{name}</span>
          {item.is_commentary && <span className="commentary-label">过程</span>}
          <time dateTime={item.created_at} title={stampLabel(item.created_at)}>{timeLabel(item.created_at)}</time>
          {optimistic && <span className="commentary-label">发送中</span>}
        </div>
        <MessageBubble variant={own ? "tint" : "ghost"} align={own ? "end" : "start"} animateIn={optimistic} className="chat-bubble">
          <MessageBubbleContent className="chat-bubble-content">
            {item.text && <div className="markdown">
              <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
                a({ href, children }) {
                  return <a href={mediaUrl(href) ?? href} target="_blank" rel="noreferrer">{children}</a>;
                },
                img({ src, alt }) {
                  const url = mediaUrl(typeof src === "string" ? src : undefined);
                  return url ? <img src={url} alt={alt || "图片"} referrerPolicy="no-referrer" /> : alt || null;
                },
                pre({ children }) { return <pre tabIndex={0}>{children}</pre>; },
                table({ children }) { return <div className="markdown-table" tabIndex={0}><table>{children}</table></div>; },
              }}>{normalizeChatMarkdown(item.text)}</Markdown>
            </div>}
            {!!item.attachments.length && <div className="message-attachments">
              {item.attachments.map((attachment, index) => <AttachmentLink
                key={`${attachment.url || attachment.filename}-${index}`} attachment={attachment} api={api} />)}
            </div>}
            {!own && !item.is_commentary && !!choices.length && (
              <MessageChoices choices={choices} onPick={onPickChoice} disabled={sending} />
            )}
          </MessageBubbleContent>
        </MessageBubble>
      </div>
    </article>
  );
}

function MessageDays({
  items, api, onPickChoice, sending,
}: {
  items: MuseMessage[];
  api: ConsoleApi;
  onPickChoice: (option: string) => void;
  sending: boolean;
}) {
  let previousDay = "";
  return items.map((item) => {
    const date = dayLabel(item.created_at);
    const divider = date !== previousDay;
    previousDay = date;
    return (
      <div key={messageKey(item)} className="message-entry">
        {divider && <div className="chat-date">{date}</div>}
        <Message item={item} api={api} onPickChoice={onPickChoice} sending={sending} />
      </div>
    );
  });
}

interface SessionRailProps {
  sessions: Resource<MuseSession[]>;
  currentKey: string;
  select: (key: string) => void;
  creating: boolean;
  createOpen: boolean;
  setCreateOpen: (open: boolean) => void;
  createTitle: string;
  setCreateTitle: (name: string) => void;
  createError: string;
  onCreate: (event: FormEvent) => void;
}

function SessionRail({
  sessions, currentKey, select, creating, createOpen, setCreateOpen, createTitle, setCreateTitle, createError, onCreate,
}: SessionRailProps) {
  const items = useMemo<SidebarResource[]>(() => {
    const result = sessions.data ?? [];
    const leaf = (session: MuseSession): SidebarResource => ({
      id: sessionKey(session.session_id), kind: "file",
      label: sessionTitle(session) + (session.archived ? "（已归档）" : ""),
    });
    const main = result.filter(({ is_main }) => is_main).map(leaf);
    const side = result.filter(({ is_main }) => !is_main)
      .sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.updated_at_ms - a.updated_at_ms).map(leaf);
    return side.length ? [...main, { id: sideGroup, label: "侧边对话", kind: "folder", children: side }] : main;
  }, [sessions.data]);

  return (
    <div className="session-rail">
      <div className="session-create">
        <Button size="sm" variant="outline" className="session-create-button" aria-expanded={createOpen}
          onClick={() => setCreateOpen(!createOpen)} disabled={creating || !sessions.data}>
          <Plus size={17} />新建侧边对话
        </Button>
        {createOpen && (
          <form className="create-form" onSubmit={onCreate}>
            <input autoFocus required aria-label="侧边对话名称" placeholder="侧边对话名称"
              value={createTitle} readOnly={creating} onChange={(event) => setCreateTitle(event.target.value)}
              onKeyDown={(event) => { if (event.key === "Escape" && !creating) { event.stopPropagation(); setCreateOpen(false); } }} />
            {createError && <p className="field-error" role="alert">{createError}</p>}
            <div>
              <Button size="sm" variant="ghost" disabled={creating} onClick={() => setCreateOpen(false)}>取消</Button>
              <Button size="sm" type="submit" disabled={creating || !createTitle.trim()}>{creating ? "正在创建…" : "创建"}</Button>
            </div>
          </form>
        )}
      </div>
      <div className="session-list">
        {!!sessions.error && <Trouble retry={() => void sessions.refresh()}>{errorText(sessions.error, "读取对话列表失败。")}</Trouble>}
        {!sessions.data && sessions.loading && <Busy>正在读取对话</Busy>}
        {sessions.data && <AISidebar items={items} readOnly activeId={currentKey} onActiveChange={select}
          defaultExpandedIds={[sideGroup]} ariaLabel="对话列表" className="chat-tree"
          renderIcon={(item) => item.kind === "folder" ? <ChevronRight size={16} className="session-chevron" /> : <MessageSquare size={16} />} />}
      </div>
    </div>
  );
}

function Composer({ draft, update, send, sending, disabled, feedback }: {
  draft: Draft; update: (draft: Draft) => void; send: (text: string) => void;
  sending: boolean; disabled: boolean; feedback?: ReactNode;
}) {
  const picker = useRef<HTMLInputElement>(null);
  function handlePaste(event: ClipboardEvent<HTMLDivElement>) {
    if (disabled || sending) return;
    const pasted: File[] = [];
    for (const item of Array.from(event.clipboardData?.items ?? [])) {
      if (item.kind === "file") {
        const file = item.getAsFile();
        if (file) pasted.push(file);
      }
    }
    if (pasted.length) {
      update({ ...draft, files: [...draft.files, ...pasted] });
      if (!event.clipboardData?.getData("text/plain")) event.preventDefault();
    }
  }
  return (
    <div className="composer-foot">
      <div className="composer-width" onPaste={handlePaste}>
        {feedback}
        {!sending && !!draft.files.length && (
          <ul className="draft-attachments" aria-label="待发送附件">
            {draft.files.map((file, index) => {
              const Icon = file.type.startsWith("image/") ? ImageIcon : FileText;
              return <li className="attachment-chip" key={`${file.name}-${file.lastModified}-${index}`}>
                <Icon size={15} aria-hidden="true" /><span title={file.name}>{file.name}</span>
                <small>{fileSize(file.size)}</small>
                <button type="button" aria-label={`移除 ${file.name}`}
                  onClick={() => update({ ...draft, files: draft.files.filter((_, i) => i !== index) })}>
                  <X size={14} />
                </button>
              </li>;
            })}
          </ul>
        )}
        <input ref={picker} type="file" multiple hidden aria-label="选择附件"
          onChange={(event) => {
            const files = Array.from(event.currentTarget.files ?? []);
            if (files.length) update({ ...draft, files: [...draft.files, ...files] });
            event.currentTarget.value = "";
          }} />
        <PromptInput value={sending ? "" : draft.text} onValueChange={(text) => update({ ...draft, text })}
          onSubmit={send} minRows={2} maxRows={6} className="chat-composer" autoComplete="off"
          disabled={disabled} readOnly={sending} loading={sending} hasAttachment={!sending && !!draft.files.length}
          labels={{ placeholder: "发送消息，或拖拽 / 粘贴文件给 Muse", label: "消息", send: "发送消息", waiting: "正在等待 Muse 回复" }}
          leadingAction={<Button variant="ghost" size="icon" className="add-attachment" aria-label="上传图片或文件" title="上传图片或文件"
            disabled={disabled || sending} onClick={() => picker.current?.click()}><Paperclip size={19} /></Button>} />
      </div>
    </div>
  );
}

export function ChatPage({ api, live, active, notify }: {
  api: ConsoleApi; live: ReturnType<typeof useLiveActivity>; active: boolean; notify: Notify;
}) {
  const sessions = useResource(api.chats);
  const [selectedKey, setSelectedKey] = useState(sessionKey(null));
  const [history, setHistory] = useState<Record<string, MuseMessage[]>>({});
  const [readError, setReadError] = useState<{ key: string; message: string }>();
  const [reading, setReading] = useState(false);
  const [reload, setReload] = useState(0);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [pending, setPending] = useState<Record<string, Turn>>({});
  const [sendNotes, setSendNotes] = useState<Record<string, string>>({});
  const [drawer, setDrawer] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createTitle, setCreateTitle] = useState("");
  const [createError, setCreateError] = useState("");
  const [dragging, setDragging] = useState(false);
  const dragDepth = useRef(0);
  const sends = useRef(new Set<string>());
  const nextTurn = useRef(0);
  const viewport = useRef<HTMLDivElement>(null);
  const stream = useRef<HTMLDivElement>(null);
  const followTail = useRef(true);
  const previousSession = useRef<string | undefined>(undefined);

  const available = sessions.data;
  const selected = available?.find((session) => sessionKey(session.session_id) === selectedKey)
    ?? available?.find(({ is_main }) => is_main) ?? available?.[0];
  const sessionId = selected?.session_id;
  const key = selected ? sessionKey(selected.session_id) : selectedKey;
  const turn = pending[key];
  const draft = drafts[key] ?? emptyDraft;
  const messages = history[key];
  const cursor = live.chatCursors[key];
  const reconnects = live.reconnects;
  const refreshSessions = sessions.refresh;

  useEffect(() => {
    if (reconnects && active) void refreshSessions();
  }, [reconnects, active, refreshSessions]);

  useEffect(() => {
    if (!active || sessionId === undefined || turn) return;
    const controller = new AbortController();
    setReading(true);
    setReadError(undefined);
    void api.messages(sessionId, controller.signal).then(
      (list) => {
        if (controller.signal.aborted) return;
        const ordered = [...list].sort((a, b) => a.seq && b.seq && a.seq !== b.seq
          ? a.seq - b.seq : Date.parse(a.created_at) - Date.parse(b.created_at));
        setHistory((previous) => ({ ...previous, [key]: ordered }));
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setReadError({ key, message: errorText(error, "读取消息失败。") });
      },
    ).finally(() => { if (!controller.signal.aborted) setReading(false); });
    return () => controller.abort();
  }, [api, active, sessionId, turn, key, cursor, reconnects, reload]);

  useEffect(() => {
    const wide = matchMedia("(min-width: 1100px)");
    const close = () => { if (wide.matches) setDrawer(false); };
    wide.addEventListener("change", close);
    return () => wide.removeEventListener("change", close);
  }, []);

  useLayoutEffect(() => {
    const node = viewport.current;
    if (!active || !node) return;
    if (previousSession.current !== key) {
      previousSession.current = key;
      followTail.current = true;
    }
    if (followTail.current) node.scrollTop = node.scrollHeight;
  }, [active, key, messages, turn, readError]);

  useEffect(() => {
    const content = stream.current;
    const node = viewport.current;
    if (!active || !content || !node) return;
    const observer = new ResizeObserver(() => {
      if (followTail.current) node.scrollTop = node.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [active]);

  function select(id: string) {
    setSelectedKey(id);
    setDrawer(false);
  }

  async function create(event: FormEvent) {
    event.preventDefault();
    const title = createTitle.trim();
    if (creating || !title) return;
    setCreating(true);
    setCreateError("");
    try {
      const { session } = await api.createChat(title);
      sessions.update((previous) => [...(previous ?? []).filter((item) => item.session_id !== session.session_id), session]);
      select(sessionKey(session.session_id));
      setCreateOpen(false);
      setCreateTitle("");
      notify({ title: "已新建侧边对话", description: session.title, status: "success" });
    } catch (error) {
      setCreateError(errorText(error, "新建侧边对话失败。"));
    } finally {
      setCreating(false);
    }
  }

  function updateDraft(next: Draft) {
    setDrafts((previous) => ({ ...previous, [key]: next }));
    if (sendNotes[key]) setSendNotes((previous) => ({ ...previous, [key]: "" }));
  }

  async function send(text: string, includeDraftFiles = true) {
    const files = includeDraftFiles ? draft.files : [];
    if (sessionId === undefined || sends.current.has(key) || !text && !files.length) return;
    sends.current.add(key);
    const next: Turn = { id: ++nextTurn.current, draft: { text, files }, createdAt: new Date().toISOString() };
    followTail.current = true;
    setPending((previous) => ({ ...previous, [key]: next }));
    setSendNotes((previous) => ({ ...previous, [key]: "" }));
    try {
      const { reply } = await api.send(text, sessionId, files);
      const updates = replyMessages(reply, toOutgoing(next, sessionId));
      setHistory((previous) => {
        const unique = new Map((previous[key] ?? []).map((item) => [messageKey(item), item]));
        for (const item of updates) unique.set(messageKey(item), item);
        return { ...previous, [key]: [...unique.values()].slice(-50) };
      });
      if (includeDraftFiles) setDrafts((previous) => ({ ...previous, [key]: emptyDraft }));
      if (reply.timed_out) {
        setSendNotes((previous) => ({ ...previous, [key]: "等待 Muse 回复超时。可刷新消息查看后续回复。" }));
      }
    } catch (error) {
      setSendNotes((previous) => ({ ...previous, [key]: errorText(error, "发送失败，草稿已保留。") }));
    } finally {
      sends.current.delete(key);
      setPending((previous) => {
        const next = { ...previous };
        delete next[key];
        return next;
      });
    }
  }

  const railProps = {
    sessions, currentKey: key, select, creating, createOpen, setCreateOpen, createTitle,
    setCreateTitle: (name: string) => { setCreateTitle(name); setCreateError(""); },
    createError, onCreate: (event: FormEvent) => void create(event),
  };
  const refreshMessages = () => setReload((version) => version + 1);
  const failedRead = readError?.key === key ? readError.message : undefined;
  const canAttach = !!selected && !turn;

  function hasDraggedFiles(event: DragEvent<HTMLElement>) {
    return Array.from(event.dataTransfer?.types ?? []).includes("Files");
  }

  function onDragEnter(event: DragEvent<HTMLElement>) {
    if (!canAttach || !hasDraggedFiles(event)) return;
    event.preventDefault();
    dragDepth.current += 1;
    setDragging(true);
  }

  function onDragOver(event: DragEvent<HTMLElement>) {
    if (!canAttach || !hasDraggedFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }

  function onDragLeave(event: DragEvent<HTMLElement>) {
    if (!dragging) return;
    event.preventDefault();
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (dragDepth.current === 0) setDragging(false);
  }

  function onDrop(event: DragEvent<HTMLElement>) {
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    if (!canAttach) return;
    const dropped = Array.from(event.dataTransfer?.files ?? []);
    if (dropped.length) updateDraft({ ...draft, files: [...draft.files, ...dropped] });
  }

  return (
    <div className="chat-page">
      <aside className="desktop-sessions" aria-label="对话列表"><SessionRail {...railProps} /></aside>
      <section className={cn("conversation", dragging && "is-dragging")} aria-labelledby="conversation-title"
        onDragEnter={onDragEnter} onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
        {dragging && (
          <div className="chat-drop-overlay" aria-hidden="true">
            <div className="chat-drop-card">
              <Upload size={24} />
              <span>松开即可添加图片或文件</span>
            </div>
          </div>
        )}
        <header className="conversation-header">
          <div className="conversation-heading">
            <MessageSquare size={19} aria-hidden="true" />
            <h1 id="conversation-title">{selected ? sessionTitle(selected) : "对话台"}</h1>
          </div>
          <div className="conversation-actions">
            <Sheet open={drawer && active} onOpenChange={setDrawer}>
              <SheetTrigger asChild>
                <Button variant="outline" size="sm" className="mobile-sessions action-button">
                  切换对话<ChevronDown size={14} />
                </Button>
              </SheetTrigger>
              <SheetContent side="left" className="chat-drawer" aria-describedby={undefined}>
                <SheetTitle>对话列表</SheetTitle>
                <SessionRail {...railProps} />
              </SheetContent>
            </Sheet>
            <Button size="icon" variant="ghost" aria-label="刷新消息" title="刷新消息" className="refresh-messages"
              disabled={reading || !!turn || !selected} onClick={refreshMessages}>
              <RefreshCw size={17} className={reading && !turn ? "motion-safe:animate-spin" : ""} />
            </Button>
          </div>
        </header>
        <div ref={viewport} className="chat-viewport" onScroll={(event) => {
          const element = event.currentTarget;
          followTail.current = element.scrollHeight - element.clientHeight - element.scrollTop < 80;
        }}>
          <div ref={stream} className="chat-timeline">
            {failedRead && <Trouble retry={refreshMessages}>{failedRead}</Trouble>}
            {!selected && sessions.loading && <Busy>正在载入对话台</Busy>}
            {!selected && !!sessions.error && <div className="mobile-session-error">
              <Trouble retry={() => void sessions.refresh()}>{errorText(sessions.error, "读取对话列表失败。")}</Trouble>
            </div>}
            {selected && !messages && !turn && !failedRead && <Busy>正在载入消息</Busy>}
            {selected && !!messages && !messages.length && !turn && !failedRead && (
              <EmptyState icon={<Mark className="chat-empty-mark" />} title="开始对话">发送消息或添加附件。</EmptyState>
            )}
            {!selected && !!available && !available.length && <EmptyState icon={<MessageSquare size={22} />} title="暂无对话" />}
            {!!messages?.length && <MessageDays items={messages} api={api}
              onPickChoice={(option) => void send(option, false)} sending={!!turn} />}
            {turn && sessionId !== undefined && <>
              <Message item={toOutgoing(turn, sessionId)} api={api} optimistic />
              <div className="thinking-row" role="status"><Mark className="message-avatar" />
                <ThinkingShimmer>正在等待 Muse 回复…</ThinkingShimmer>
              </div>
            </>}
          </div>
        </div>
        <Composer key={key} draft={draft} update={updateDraft} send={(text) => void send(text)} sending={!!turn}
          disabled={!selected} feedback={sendNotes[key] && <Trouble>{sendNotes[key]}</Trouble>} />
      </section>
    </div>
  );
}
