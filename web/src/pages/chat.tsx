import {
  useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState,
  type ClipboardEvent, type DragEvent, type FormEvent, type MouseEvent,
} from "react";
import {
  Archive, ArchiveRestore, ArrowDown, AtSign, Check, ChevronDown, ChevronRight, ChevronUp, Copy,
  Download, FileText, ImageIcon, MessageSquare, Paperclip, Pin, Plus, RefreshCw, Reply, RotateCcw, Search, Upload, X,
} from "lucide-react";
import { AlertDialog } from "radix-ui";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { AISidebar, type SidebarResource } from "@/components/agents/ai-sidebar";
import { ThinkingShimmer } from "@/components/agents/loading-states/thinking-shimmer";
import { MessageBubble, MessageBubbleContent } from "@/components/agents/message-bubble";
import { PromptInput } from "@/components/agents/prompt-input";
import { Busy, EmptyState, Mark, Trouble, type Notify } from "@/components/console/primitives";
import { SessionActions } from "@/components/console/session-actions";
import { copyText } from "@/components/console/copy";
import { Button } from "@/components/motion/button/base";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { sessionKey, type useLiveActivity } from "@/hooks/use-live-activity";
import { useResource, type Resource } from "@/hooks/use-resource";
import { ApiError, errorText, type ChatAction, type ConsoleApi } from "@/lib/api";
import { normalizeChatMarkdown } from "@/lib/chat-markdown";
import type { Attachment, MuseChoiceGroup, MuseMessage, MuseReply, MuseSession, SessionId } from "@/lib/contracts";
import { dayLabel, fileSize, sessionTitle, stampLabel, timeLabel } from "@/lib/presentation";
import { cn } from "@/lib/utils";

type Draft = { text: string; files: File[] };
export type AccountDrafts = Map<string, { selected: string; byChat: Record<string, Draft> }>;
type Turn = { id: number; draft: Draft; createdAt: string; state: "sending" | "merged" };
type SendNote = { id: number; message: string; draft?: Draft };
type TurnResult = { kind: "merged" } | { kind: "reply"; reply: MuseReply } | { kind: "failed"; message: string };
type ConversationState = {
  draft: Draft; messages?: MuseMessage[]; pending: Turn[]; sendNotes: SendNote[];
  hasEarlier?: boolean; expanded?: boolean;
};
const historyPageSize = 50;
const emptyDraft: Draft = { text: "", files: [] };
const emptyConversation: ConversationState = { draft: emptyDraft, pending: [], sendNotes: [] };
const sideGroup = "side-chats";
const archiveGroup = "archived-chats";
const composerInputId = "chat-composer-input";

function messageKey(message: MuseMessage) {
  return message.message_id || `${message.seq}:${message.role}:${message.created_at}`;
}

function uniqueMessages(items: MuseMessage[]) {
  return [...new Map(items.map((item) => [messageKey(item), item])).values()];
}

function historyPage(items: MuseMessage[]) {
  const ordered = uniqueMessages(items).sort((a, b) => a.seq && b.seq && a.seq !== b.seq
    ? a.seq - b.seq : Date.parse(a.created_at) - Date.parse(b.created_at));
  const messages = ordered.slice(-historyPageSize);
  // A page can contain several presentations of the same message.
  return { messages, hasEarlier: items.length > historyPageSize && messages[0]?.seq > 1 };
}

function refreshHistory(chat: ConversationState, latest: ReturnType<typeof historyPage>, browsing: boolean): ConversationState {
  if (chat.pending.length) return chat;
  // Keep a contiguous prefix only if the new snapshot and the loaded history overlap.
  const first = latest.messages[0];
  if ((chat.expanded || browsing) && chat.messages && first && latest.hasEarlier) {
    const overlap = chat.messages.findIndex((item) => messageKey(item) === messageKey(first));
    if (overlap >= 0) return { ...chat, messages: uniqueMessages([...chat.messages.slice(0, overlap), ...latest.messages]) };
  }
  return { ...chat, ...latest, expanded: false };
}

function outgoingId(turn: Turn) {
  return `local-${turn.id}`;
}

function toOutgoing(turn: Turn, sessionId: SessionId): MuseMessage {
  return {
    session_id: sessionId, message_id: outgoingId(turn), seq: 0, role: "user",
    text: turn.draft.text, is_commentary: false, created_at: turn.createdAt,
    attachments: turn.draft.files.map((file) => ({
      filename: file.name, mime_type: file.type, kind: file.type.startsWith("image/") ? "image" : "file", size_bytes: file.size,
    })),
  };
}

function replyMessages(reply: MuseReply, outgoing: Turn) {
  const items = [...reply.messages];
  let lastAnswer = items.length - 1;
  while (lastAnswer >= 0 && (items[lastAnswer].role !== "assistant" || items[lastAnswer].is_commentary)) lastAnswer--;
  if (lastAnswer === -1 && (reply.text || reply.attachments.length || reply.choices?.length)) {
    items.push({
      session_id: reply.session_id, message_id: `reply-${outgoingId(outgoing)}`, seq: reply.last_seq,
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

function mergeReply(messages: MuseMessage[], reply: MuseReply, turns: Turn[]) {
  const anchor = outgoingId(turns[turns.length - 1]);
  const existing = new Set(messages.map(messageKey));
  const confirmed = new Map<string, MuseMessage>();
  let userIndex = 0;
  const answers = replyMessages(reply, turns[0]).filter((item) => {
    if (item.role === "user" && userIndex < turns.length) {
      confirmed.set(outgoingId(turns[userIndex++]), item);
      return false;
    }
    const id = messageKey(item);
    if (existing.has(id)) {
      confirmed.set(id, item);
      return false;
    }
    return true;
  });
  // Keep the send order even when HTTP replies arrive out of order.
  return uniqueMessages(messages.flatMap((item) => {
    const id = messageKey(item);
    const outgoing = confirmed.get(id) ?? item;
    return id === anchor ? [outgoing, ...answers] : [outgoing];
  }));
}

function settleTurn(chat: ConversationState, turn: Turn, result: TurnResult): ConversationState {
  const index = chat.pending.findIndex(({ id }) => id === turn.id);
  if (result.kind === "merged" && index > 0) {
    return {
      ...chat,
      pending: chat.pending.map((item) => item.id === turn.id ? { ...item, state: "merged" } : item),
    };
  }
  // A reply (or failure) settles any following acknowledgements up to the next
  // outstanding request. If an acknowledgement arrives last, it can settle here too.
  const next = chat.pending.findIndex((item, position) => position > index && item.state === "sending");
  const end = next === -1 ? chat.pending.length : next;
  const pending = [...chat.pending.slice(0, index), ...chat.pending.slice(end)];
  let messages = chat.messages ?? [];
  let note: SendNote | undefined;
  if (result.kind === "reply") {
    messages = mergeReply(messages, result.reply, chat.pending.slice(index, end));
    if (result.reply.timed_out) note = { id: turn.id, message: "等待 Muse 回复超时。可刷新消息查看后续回复。" };
  } else if (result.kind === "failed") {
    messages = messages.filter((item) => messageKey(item) !== outgoingId(turn));
    note = { id: turn.id, message: result.message, draft: turn.draft };
  }
  return {
    ...chat, pending, messages,
    sendNotes: note ? [...chat.sendNotes, note] : chat.sendNotes,
  };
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

interface MessageActions {
  copy: (text: string) => void;
  quote?: (text: string) => void;
  regenerate?: () => void;
}

function Message({
  item, api, pendingState, onPickChoice, choicesDisabled, copy, quote, regenerate,
}: MessageActions & {
  item: MuseMessage;
  api: ConsoleApi;
  pendingState?: Turn["state"];
  onPickChoice?: (option: string) => void;
  choicesDisabled?: boolean;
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
          {pendingState && <span className="commentary-label">{pendingState === "merged" ? "已插话" : "发送中"}</span>}
          {!pendingState && item.text && <div className="message-actions">
            <button type="button" aria-label="复制消息" title="复制消息" onClick={() => copy(item.text)}><Copy size={14} /></button>
            {quote && <button type="button" aria-label="引用回复" title="引用回复" onClick={() => quote(item.text)}><Reply size={15} /></button>}
            {regenerate && <button type="button" aria-label="重新生成" title="重新生成" onClick={regenerate}><RotateCcw size={14} /></button>}
          </div>}
        </div>
        <MessageBubble variant={own ? "tint" : "ghost"} align={own ? "end" : "start"} animateIn={!!pendingState} className="chat-bubble">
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
              <MessageChoices choices={choices} onPick={onPickChoice} disabled={choicesDisabled} />
            )}
          </MessageBubbleContent>
        </MessageBubble>
      </div>
    </article>
  );
}

function MessageDays({
  items, api, onPickChoice, pending, copy, quote, regenerate,
}: MessageActions & {
  items: MuseMessage[];
  api: ConsoleApi;
  onPickChoice: (option: string) => void;
  pending: Turn[];
}) {
  const pendingStates = new Map(pending.map((turn) => [outgoingId(turn), turn.state]));
  const last = items[items.length - 1];
  let previousDay = "";
  return items.map((item) => {
    const id = messageKey(item);
    const date = dayLabel(item.created_at);
    const divider = date !== previousDay;
    previousDay = date;
    return (
      <div key={id} className="message-entry">
        {divider && <div className="chat-date">{date}</div>}
        <Message item={item} api={api} onPickChoice={onPickChoice} copy={copy} quote={quote}
          regenerate={item === last && item.role === "assistant" && !item.is_commentary ? regenerate : undefined}
          pendingState={pendingStates.get(id)} choicesDisabled={!quote || !!pending.length} />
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
  const [filter, setFilter] = useState("");
  const keyword = filter.trim().toLocaleLowerCase();
  const items = useMemo<SidebarResource[]>(() => {
    const result = (sessions.data ?? []).filter((item) => sessionTitle(item).toLocaleLowerCase().includes(keyword));
    const leaf = (session: MuseSession): SidebarResource => ({
      id: sessionKey(session.session_id), kind: "file",
      label: sessionTitle(session),
    });
    const tree = result.filter(({ is_main }) => is_main).map(leaf);
    const side = result.filter(({ is_main, archived }) => !is_main && !archived)
      .sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.updated_at_ms - a.updated_at_ms);
    const archived = result.filter((item) => item.archived);
    if (side.length) tree.push({ id: sideGroup, label: "侧边对话", kind: "folder", children: side.map(leaf) });
    if (archived.length) tree.push({ id: archiveGroup, label: "已归档", kind: "folder", children: archived.map(leaf) });
    return tree;
  }, [sessions.data, keyword]);
  const pinned = new Set(sessions.data?.filter((s) => s.pinned && !s.is_main && !s.archived).map((s) => sessionKey(s.session_id)));

  return (
    <div className="session-rail">
      <div className="session-create">
        <Button size="sm" variant="outline" className="session-create-button" aria-expanded={createOpen}
          onClick={() => { setFilter(""); setCreateOpen(!createOpen); }} disabled={creating || !sessions.data}>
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
      <div className="session-filter">
        <Search size={15} aria-hidden="true" />
        <input type="search" aria-label="搜索对话名称" placeholder="搜索对话名称" value={filter}
          onChange={(e) => setFilter(e.target.value)} />
      </div>
      <div className="session-list">
        {!!sessions.error && <Trouble retry={() => void sessions.refresh()}>{errorText(sessions.error, "读取对话列表失败。")}</Trouble>}
        {!sessions.data && sessions.loading && <Busy>正在读取对话</Busy>}
        {sessions.data && !items.length && keyword && <p className="session-no-results">未找到匹配的对话</p>}
        {sessions.data && <AISidebar key={keyword ? "filtered" : "all"} items={items} readOnly activeId={currentKey} onActiveChange={select}
          defaultExpandedIds={[sideGroup, archiveGroup]} ariaLabel="对话列表" className="chat-tree"
          renderIcon={(item) => item.kind === "folder" ? <ChevronRight size={16} className="session-chevron" />
            : pinned.has(item.id) ? <Pin size={15} className="session-pin" aria-label="已置顶" /> : <MessageSquare size={16} />} />}
      </div>
    </div>
  );
}

function Composer({ draft, update, send, replying, disabled, jumpToLatest }: {
  draft: Draft; update: (draft: Draft) => void; send: (text: string) => void;
  replying: boolean; disabled: boolean; jumpToLatest?: () => void;
}) {
  const picker = useRef<HTMLInputElement>(null);
  function handlePaste(event: ClipboardEvent<HTMLDivElement>) {
    if (disabled) return;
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
        {!!draft.files.length && (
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
        <PromptInput id={composerInputId} value={draft.text} onValueChange={(text) => update({ ...draft, text })}
          onSubmit={send} minRows={2} maxRows={6} className="chat-composer" autoComplete="off"
          disabled={disabled} hasAttachment={!!draft.files.length}
          labels={{ placeholder: "发送消息，或拖拽 / 粘贴文件给 Muse", label: "消息", send: "发送消息" }}
          leadingAction={<>
            <Button variant="ghost" size="icon" className="add-attachment" aria-label="上传图片或文件" title="上传图片或文件"
              disabled={disabled} onClick={() => picker.current?.click()}><Paperclip size={19} /></Button>
            {jumpToLatest && <Button size="sm" variant="secondary" className="latest-control" onClick={jumpToLatest}>
              <ArrowDown size={15} />回到最新
            </Button>}
            <span className="composer-status" role="status">{replying ? "Muse 正在回复…" : ""}</span>
          </>} />
      </div>
    </div>
  );
}

export function ChatPage({ api, live, active, notify, selectedKey, onSelect, onSearch, drafts }: {
  drafts: AccountDrafts;
  api: ConsoleApi; live: ReturnType<typeof useLiveActivity>; active: boolean; notify: Notify;
  selectedKey: string; onSelect: (key: string) => void; onSearch: () => void;
}) {
  const { reconnects, sessionRevision } = live;
  const sessions = useResource(useCallback((signal: AbortSignal) => api.chats(signal), [api, sessionRevision]), active);
  const [conversations, setConversations] = useState<Record<string, ConversationState>>(() =>
    Object.fromEntries(Object.entries(drafts.get(api.accountId)?.byChat ?? {}).map(([key, draft]) => [key, { ...emptyConversation, draft }])));
  useLayoutEffect(() => {
    const byChat: Record<string, Draft> = {};
    for (const [key, { draft }] of Object.entries(conversations)) {
      if (draft.text || draft.files.length) byChat[key] = draft;
    }
    drafts.set(api.accountId, { selected: selectedKey, byChat });
  }, [api.accountId, conversations, drafts, selectedKey]);
  const [readError, setReadError] = useState<{ key: string; message: string }>();
  const [reading, setReading] = useState(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [earlierError, setEarlierError] = useState("");
  const [showLatest, setShowLatest] = useState(false);
  const earlierRequest = useRef<AbortController>(null);
  const scrollAnchor = useRef<{ row: HTMLElement; top: number }>(null);
  const [reload, setReload] = useState(0);
  const [drawer, setDrawer] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [managing, setManaging] = useState(false);
  const [regenerate, setRegenerate] = useState<MuseMessage>();
  const [createTitle, setCreateTitle] = useState("");
  const [createError, setCreateError] = useState("");
  const [dragging, setDragging] = useState(false);
  const dragDepth = useRef(0);
  const nextTurn = useRef(0);
  const viewport = useRef<HTMLDivElement>(null);
  const stream = useRef<HTMLDivElement>(null);
  const followTail = useRef(true);
  const previousSession = useRef<string | undefined>(undefined);

  const available = sessions.data;
  const selected = available?.find((session) => sessionKey(session.session_id) === selectedKey);
  const sessionId = selected?.session_id;
  const key = selectedKey;
  const { draft, messages, pending, sendNotes, hasEarlier } = conversations[key] ?? emptyConversation;
  const replying = pending.length > 0;
  const writable = !!selected && !selected.archived && !managing;
  const cursor = live.chatCursors[key];
  const updateConversation = useCallback((apply: (chat: ConversationState) => ConversationState) => {
    setConversations((previous) => ({ ...previous, [key]: apply(previous[key] ?? emptyConversation) }));
  }, [key]);

  useEffect(() => {
    if (!active || sessionId === undefined || replying) {
      setReading(false);
      return;
    }
    const controller = new AbortController();
    setReading(true);
    setReadError(undefined);
    void api.messages(sessionId, controller.signal, { limit: historyPageSize + 1 }).then(
      (list) => {
        if (controller.signal.aborted) return;
        const latest = historyPage(list);
        const browsing = !followTail.current || !!earlierRequest.current;
        updateConversation((chat) => refreshHistory(chat, latest, browsing));
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setReadError({ key, message: errorText(error, "读取消息失败。") });
      },
    ).finally(() => { if (!controller.signal.aborted) setReading(false); });
    return () => controller.abort();
  }, [api, active, sessionId, replying, key, cursor, reconnects, reload, updateConversation]);

  useLayoutEffect(() => {
    setLoadingEarlier(false);
    setEarlierError("");
    setRegenerate(undefined);
    return () => {
      earlierRequest.current?.abort();
      earlierRequest.current = null;
      scrollAnchor.current = null;
    };
  }, [active, key]);

  async function loadEarlier() {
    const beforeSeq = messages?.[0]?.seq;
    if (!beforeSeq || earlierRequest.current || sessionId === undefined || !hasEarlier) return;
    const controller = new AbortController();
    earlierRequest.current = controller;
    setLoadingEarlier(true);
    setEarlierError("");
    try {
      const result = await api.messages(sessionId, controller.signal, { beforeSeq, limit: historyPageSize + 1 });
      if (controller.signal.aborted) return;
      const earlier = historyPage(result.filter((item) => item.seq < beforeSeq));
      const row = stream.current?.querySelector<HTMLElement>(".chat-message");
      if (row) scrollAnchor.current = { row, top: row.getBoundingClientRect().top };
      updateConversation((chat) => {
        if (chat.messages?.[0]?.seq !== beforeSeq) return chat;
        return { ...chat, expanded: true, hasEarlier: earlier.hasEarlier,
          messages: uniqueMessages([...earlier.messages, ...chat.messages]) };
      });
    } catch (error) {
      if (!controller.signal.aborted) setEarlierError(errorText(error, "读取更早消息失败。"));
    } finally {
      if (!controller.signal.aborted) {
        earlierRequest.current = null;
        setLoadingEarlier(false);
      }
    }
  }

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
      setShowLatest(false);
    }
    const anchor = scrollAnchor.current;
    scrollAnchor.current = null;
    if (anchor && node.contains(anchor.row) && !followTail.current) {
      node.scrollTop += anchor.row.getBoundingClientRect().top - anchor.top;
    }
    if (followTail.current) node.scrollTop = node.scrollHeight;
  }, [active, key, messages, pending, readError, sendNotes, loadingEarlier]);

  useEffect(() => {
    const content = stream.current;
    const node = viewport.current;
    if (!active || !content || !node) return;
    const observer = new ResizeObserver(() => {
      if (followTail.current) node.scrollTop = node.scrollHeight;
    });
    observer.observe(content);
    observer.observe(node);
    return () => observer.disconnect();
  }, [active]);

  function select(id: string) {
    onSelect(id);
    setDrawer(false);
  }

  async function create(event: FormEvent) {
    event.preventDefault();
    const title = createTitle.trim();
    if (creating || managing || !title) return;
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

  async function manage(action: ChatAction, title?: string) {
    if (!sessionId || managing || creating) return;
    setManaging(true);
    try {
      const updated = await api.updateChat(sessionId, action, title);
      sessions.update(() => updated);
      const labels = { pin: "已置顶", unpin: "已取消置顶", rename: "对话已重命名", archive: "对话已归档", unarchive: "对话已恢复" };
      notify({ title: labels[action], status: "success" });
    } finally {
      setManaging(false);
    }
  }

  function updateDraft(next: Draft) {
    updateConversation((chat) => ({ ...chat, draft: next }));
  }

  function quote(text: string) {
    const block = text.trim().replace(/^/gm, "> ");
    updateDraft({ ...draft, text: block + "\n\n" + draft.text });
    requestAnimationFrame(() => {
      const input = document.getElementById(composerInputId) as HTMLTextAreaElement | null;
      input?.focus({ preventScroll: true });
      input?.setSelectionRange(input.value.length, input.value.length);
    });
  }

  function restoreDraft(note: SendNote) {
    const recovered = note.draft;
    if (!recovered) return;
    updateConversation((chat) => ({
      ...chat,
      draft: {
        text: [chat.draft.text, recovered.text].filter(Boolean).join("\n\n"),
        files: [...chat.draft.files, ...recovered.files],
      },
      sendNotes: chat.sendNotes.filter(({ id }) => id !== note.id),
    }));
    document.getElementById(composerInputId)?.focus({ preventScroll: true });
  }

  async function send({ text, files }: Draft, source: "composer" | "action" | number) {
    if (!writable || sessionId === undefined || (!text && !files.length)) return;
    const turn: Turn = { id: ++nextTurn.current, draft: { text, files }, createdAt: new Date().toISOString(), state: "sending" };
    followTail.current = true;
    updateConversation((chat) => ({
      ...chat,
      draft: source === "composer" ? emptyDraft : chat.draft,
      sendNotes: typeof source === "number" ? chat.sendNotes.filter((note) => note.id !== source) : chat.sendNotes,
      pending: [...chat.pending, turn],
      messages: [...(chat.messages ?? []), toOutgoing(turn, sessionId)],
    }));
    try {
      const { reply, interjected } = await api.send(text, sessionId, files);
      const result: TurnResult = (interjected ?? reply.interjected) ? { kind: "merged" } : { kind: "reply", reply };
      updateConversation((chat) => settleTurn(chat, turn, result));
    } catch (error) {
      const message = `发送失败：${errorText(error, "请稍后重试。")}`;
      updateConversation((chat) => settleTurn(chat, turn, { kind: "failed", message }));
      if (error instanceof ApiError && error.status === 409) void sessions.refresh();
    }
  }

  const railProps = {
    sessions, currentKey: key, select, creating: creating || managing, createOpen, setCreateOpen, createTitle,
    setCreateTitle: (name: string) => { setCreateTitle(name); setCreateError(""); },
    createError, onCreate: (event: FormEvent) => void create(event),
  };
  const refreshMessages = () => { void sessions.refresh(); setReload((version) => version + 1); };
  const failedRead = readError?.key === key ? readError.message : undefined;
  const canAttach = writable;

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
            {selected?.archived ? <Archive size={19} /> : <MessageSquare size={19} aria-hidden="true" />}
            <h1 id="conversation-title">{selected ? sessionTitle(selected) : "对话台"}</h1>
          </div>
          <div className="conversation-actions">
            <Sheet open={drawer && active} onOpenChange={setDrawer}>
              <SheetTrigger asChild>
                <Button variant="outline" size="sm" className="mobile-sessions action-button" aria-label="切换对话">
                  切换<span>对话</span><ChevronDown size={14} />
                </Button>
              </SheetTrigger>
              <SheetContent side="left" className="chat-drawer" aria-describedby={undefined}>
                <SheetTitle>对话列表</SheetTitle>
                <SessionRail {...railProps} />
              </SheetContent>
            </Sheet>
            <Button size="icon" variant="ghost" aria-label="搜索历史消息" title="搜索历史消息" onClick={onSearch}>
              <Search size={17} aria-hidden="true" />
            </Button>
            <Button size="icon" variant="ghost" aria-label="刷新消息" title="刷新消息" className="refresh-messages"
              disabled={reading || replying || managing || sessions.loading} onClick={refreshMessages}>
              <RefreshCw size={17} className={reading && !replying ? "motion-safe:animate-spin" : ""} />
            </Button>
            {selected && !selected.is_main && !selected.archived && active &&
              <SessionActions key={key} session={selected} busy={managing || creating} replying={replying}
                update={manage} notify={notify} />}
          </div>
        </header>
        {failedRead && selected && <Trouble retry={refreshMessages}>{failedRead}</Trouble>}
        <div ref={viewport} className="chat-viewport" onScroll={(event) => {
          const element = event.currentTarget;
          followTail.current = element.scrollHeight - element.clientHeight - element.scrollTop < 80;
          setShowLatest(!followTail.current);
        }}>
          <div ref={stream} className="chat-timeline">
            {!selected && sessions.loading && <Busy>正在载入对话台</Busy>}
            {!selected && !!sessions.error && <div className="mobile-session-error">
              <Trouble retry={() => void sessions.refresh()}>{errorText(sessions.error, "读取对话列表失败。")}</Trouble>
            </div>}
            {!selected && !sessions.loading && !!available?.length && <EmptyState title="该对话已不在列表中">
              <Button size="sm" variant="outline" onClick={() => select(sessionKey(null))}>返回主对话</Button>
            </EmptyState>}
            {selected && !messages && !replying && !failedRead && <Busy>正在载入消息</Busy>}
            {selected && !!messages && !messages.length && !replying && !failedRead && !sendNotes.length && (
              <EmptyState icon={<Mark className="chat-empty-mark" />} title={selected.archived ? "暂无消息" : "开始对话"}>
                {!selected.archived && "发送消息或添加附件。"}
              </EmptyState>
            )}
            {!selected && !!available && !available.length && <EmptyState icon={<MessageSquare size={22} />} title="暂无对话" />}
            {selected && hasEarlier && <div className="history-controls">
              {earlierError && <span className="field-error" role="alert">{earlierError}</span>}
              <Button size="sm" variant="outline" disabled={loadingEarlier || reading} aria-busy={loadingEarlier}
                onClick={() => void loadEarlier()}><ChevronUp size={15} />
                {loadingEarlier ? "正在加载…" : earlierError ? "重试加载" : "加载更早消息"}
              </Button>
            </div>}
            {selected && !!messages?.length && <MessageDays items={messages} api={api} pending={pending}
              copy={(text) => void copyText(text, "已复制消息", notify)} quote={writable ? quote : undefined}
              regenerate={writable && !replying && !reading && !failedRead ? () => setRegenerate(messages[messages.length - 1]) : undefined}
              onPickChoice={(text) => void send({ text, files: [] }, "action")} />}
            {sendNotes.map((note) => (
              <div className="chat-send-note" key={note.id}>
                <Trouble>
                  {note.message}
                  {note.draft?.text && <span className="send-note-draft">{note.draft.text}</span>}
                  {!!note.draft?.files.length && (
                    <span className="send-note-draft">{note.draft.files.map((file) => file.name).join("、")}</span>
                  )}
                </Trouble>
                {note.draft && writable && <div className="send-note-actions">
                  <Button size="sm" variant="ghost" onClick={() => restoreDraft(note)}>取回草稿</Button>
                  <Button size="sm" variant="outline" disabled={replying}
                    onClick={() => { if (note.draft) void send(note.draft, note.id); }}>
                    <RotateCcw size={14} />重新发送
                  </Button>
                </div>}
              </div>
            ))}
            {replying && (
              <div className="thinking-row" aria-hidden="true"><Mark className="message-avatar" />
                <ThinkingShimmer>正在等待 Muse 回复…</ThinkingShimmer>
              </div>
            )}
          </div>
        </div>
        <AlertDialog.Root open={!!regenerate && active} onOpenChange={(open) => { if (!open) setRegenerate(undefined); }}>
          <AlertDialog.Portal>
            <AlertDialog.Overlay className="proxy-dialog-overlay" />
            <AlertDialog.Content className="panel proxy-dialog">
              <AlertDialog.Title>重新生成回答？</AlertDialog.Title>
              <AlertDialog.Description>向 Muse 发送一条新请求，保留原回答和当前草稿。</AlertDialog.Description>
              <div className="proxy-dialog-actions">
                <AlertDialog.Cancel asChild><Button variant="outline">取消</Button></AlertDialog.Cancel>
                <AlertDialog.Action asChild>
                  <Button disabled={!writable || replying || !regenerate || !messages?.length ||
                      messageKey(regenerate) !== messageKey(messages[messages.length - 1])}
                    onClick={() => void send({ text: "请为上一条回答重新生成一版，仅回复内容，无需重复执行操作。", files: [] }, "action")}>
                    重新生成
                  </Button>
                </AlertDialog.Action>
              </div>
            </AlertDialog.Content>
          </AlertDialog.Portal>
        </AlertDialog.Root>
        {selected?.archived ? <div className="archived-footer">
          <span>已归档</span>
          <Button size="sm" disabled={managing || creating} onClick={() => void manage("unarchive").catch((error) =>
            notify({ title: errorText(error, "恢复对话失败。"), status: "error" }))}>
            <ArchiveRestore size={15} />恢复对话
          </Button>
        </div> : <Composer key={key} draft={draft} update={updateDraft}
          send={(text) => void send({ text, files: draft.files }, "composer")} replying={replying}
          disabled={!writable} jumpToLatest={showLatest && selected ? () => {
            const node = viewport.current;
            if (node) node.scrollTop = node.scrollHeight;
          } : undefined} />}
      </section>
    </div>
  );
}
