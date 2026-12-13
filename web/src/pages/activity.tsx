import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity, AudioLines, CircleAlert, Download, Globe, KeyRound, LoaderCircle, MessageSquare, Pause,
  Play, RadioTower, RefreshCw, Search, ShieldCheck, SquareTerminal, Waypoints,
} from "lucide-react";
import { AgentActivity, type AgentActivityItem } from "@/components/agents/agent-activity";
import { Button } from "@/components/motion/button/base";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { Busy, EmptyState, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { ConsoleSelect } from "@/components/console/select";
import { activityKey, type useLiveActivity } from "@/hooks/use-live-activity";
import { errorText, type ConsoleApi } from "@/lib/api";
import { imChannels } from "@/lib/channels";
import type { ActivityEvent } from "@/lib/contracts";
import { channelLabel, dayLabel, stampLabel, timeLabel } from "@/lib/presentation";

const kinds = {
  message: { label: "消息", icon: MessageSquare },
  approval: { label: "审批", icon: ShieldCheck },
  push: { label: "推送", icon: RadioTower },
  auth: { label: "鉴权", icon: KeyRound },
  network: { label: "网络", icon: Globe },
  channel: { label: "渠道", icon: Waypoints },
  api: { label: "API", icon: SquareTerminal },
  media: { label: "媒体", icon: AudioLines },
  session: { label: "对话", icon: MessageSquare },
  system: { label: "系统", icon: Activity },
} as const;
const levels: Record<ActivityEvent["level"], string> = { info: "信息", warn: "警告", error: "错误", success: "成功" };
const filters = [{ id: "all", name: "全部" }, { id: "error", name: "错误" },
  ...Object.entries(kinds).map(([id, kind]) => ({ id, name: kind.label }))];
const levelOptions = [["all", "全部级别"], ["issues", "警告和错误"], ["error", "错误"], ["warn", "警告"],
  ["success", "成功"], ["info", "信息"]] as const;
const ranges = [["all", "全部时间"], ["1", "最近 1 小时"], ["24", "最近 24 小时"], ["168", "最近 7 天"]] as const;
const channels = [["all", "全部渠道"], ["web", "网页"], ...imChannels.map((ch) => [ch, channelLabel(ch)] as const)] as const;
const pageSize = 50;

function diagnostics(event: ActivityEvent) {
  const meta = event.metadata;
  if (!meta) return [];
  const yolo = meta.yolo ?? meta.yolo_mode;
  return [
    meta.code && meta.code !== "MUSE_REPLY_OK" && meta.code,
    meta.failure && ({ timeout: "请求超时", connection: "连接失败", proxy: "代理拦截" })[meta.failure],
    meta.status_code && meta.status_code > 0 ? `HTTP ${meta.status_code}` : "",
    typeof meta.duration_ms === "number" && `${meta.duration_ms.toLocaleString()} ms`,
    typeof yolo === "boolean" && !event.title.includes("YOLO") && (yolo ? "YOLO 开启" : "YOLO 关闭"),
    meta.failures ? `${event.level === "success" ? "此前失败" : "连续失败"} ${meta.failures} 次` : "",
    meta.retry_sec ? `${meta.retry_sec} 秒后可重试` : "",
    typeof meta.sent_count === "number" && `已发送 ${meta.sent_count} · 失败 ${meta.failed_count ?? 0}`,
  ].filter(Boolean);
}

function LogEntry({ event }: { event: ActivityEvent }) {
  const kind = kinds[event.kind as keyof typeof kinds];
  const Icon = event.level === "error" ? CircleAlert : kind?.icon ?? Activity;
  const date = dayLabel(event.created_at);
  const extra = diagnostics(event);
  return (
    <article className="log-entry">
      <span className="event-icon" data-level={event.level}><Icon size={17} aria-hidden="true" /></span>
      <div className="event-content">
        <h3>{event.title}</h3>
        {event.detail && <p>{event.detail}</p>}
        {extra.length > 0 && <div className="event-diagnostics">
          {extra.map((label) => <span key={String(label)}>{label}</span>)}
        </div>}
      </div>
      <div className="event-meta">
        <span className="event-kind">{kind?.label ?? event.kind}{event.channel ? ` / ${channelLabel(event.channel)}` : ""}</span>
        <span className="event-level" data-level={event.level}>{levels[event.level]}</span>
      </div>
      <time dateTime={event.created_at} title={stampLabel(event.created_at)}>
        {timeLabel(event.created_at)}
        {date !== dayLabel(new Date()) && <small>{date}</small>}
      </time>
    </article>
  );
}

export function ActivityPage({ live, api, notify }: {
  live: ReturnType<typeof useLiveActivity>; api: ConsoleApi; notify: Notify;
}) {
  const [filter, setFilter] = useState("all");
  const [query, setQuery] = useState("");
  const [level, setLevel] = useState("all");
  const [channel, setChannel] = useState("all");
  const [range, setRange] = useState("all");
  const [now, setNow] = useState(Date.now);
  const [paused, setPaused] = useState<{ events: ActivityEvent[]; at: number }>();
  const [shown, setShown] = useState(pageSize);
  const [saving, setSaving] = useState(false);
  const [exportError, setExportError] = useState("");
  const download = useRef<AbortController>(null);
  useEffect(() => () => download.current?.abort(), []);
  useEffect(() => {
    setShown(pageSize);
    setExportError("");
  }, [filter, level, query, channel, range]);
  useEffect(() => {
    if (range === "all" || paused) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [range, paused]);

  const events = paused?.events ?? live.events;
  const since = range === "all" ? 0 : (paused?.at ?? now) - Number(range) * 3_600_000;
  const filtered = !!query.trim() || [level, channel, range, filter].some((v) => v !== "all");
  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return events.filter((e) => {
      if (filter !== "all" && (filter === "error" ? e.level !== "error" : e.kind !== filter)) return false;
      if (level !== "all" && (level === "issues" ? e.level !== "error" && e.level !== "warn" : level !== e.level)) return false;
      if (channel !== "all" && e.channel !== channel && !e.metadata?.targets?.some((t) => t.channel === channel)) return false;
      if (since && Date.parse(e.created_at) < since) return false;
      return !needle || [e.title, e.detail, e.channel, e.session_id, e.metadata?.code, levels[e.level], ...diagnostics(e)]
        .join(" ").toLowerCase().includes(needle);
    });
  }, [events, filter, level, channel, since, query]);
  const errors = matches.filter((e) => e.level === "error").length;
  const warnings = matches.filter((e) => e.level === "warn").length;
  const items = useMemo<AgentActivityItem[]>(() => matches.slice(0, shown)
    .map((event) => ({ id: activityKey(event), type: "text", content: <LogEntry event={event} /> })), [matches, shown]);

  function reset() {
    setQuery(""); setFilter("all"); setLevel("all"); setRange("all"); setChannel("all");
  }

  function reload() {
    setPaused(undefined);
    setExportError("");
    live.reloadHistory.current();
  }

  async function exportLogs() {
    if (saving || !matches.length) return;
    const controller = new AbortController();
    download.current = controller;
    setSaving(true);
    setExportError("");
    try {
      await api.exportLogs(matches.flatMap(({ id }) => id === null ? [] : [id]), controller.signal);
      if (!controller.signal.aborted) notify({ title: `已导出 ${matches.length} 条脱敏日志`, status: "success" });
    } catch (error) {
      if (!controller.signal.aborted) setExportError(errorText(error, "导出失败，请重新加载日志。"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="page logs-page">
      <PageHeading title="实时日志">
        <Button variant="ghost" size="icon" aria-label="刷新日志" title="刷新日志" onClick={reload} disabled={live.historyLoading}>
          <RefreshCw size={16} className={live.historyLoading ? "motion-safe:animate-spin" : ""} />
        </Button>
        <Button variant="outline" size="sm" className="action-button" disabled={live.historyLoading}
          onClick={() => setPaused(paused ? undefined : { events: live.events, at: Date.now() })}>
          {paused ? <><Play size={15} />继续更新</> : <><Pause size={15} />暂停更新</>}
        </Button>
        <Button size="sm" className="action-button" disabled={saving || live.historyLoading || !matches.length}
          onClick={() => void exportLogs()} title="下载筛选结果和运行状态（JSON）">
          {saving ? <LoaderCircle size={15} className="motion-safe:animate-spin" /> : <Download size={15} />}
          导出脱敏日志
        </Button>
      </PageHeading>
      <div className="log-tools" role="search" aria-label="筛选日志">
        <label className="log-search"><Search size={16} />
          <input type="search" aria-label="搜索日志" placeholder="搜索日志、错误码或会话 ID" value={query}
            onChange={(e) => setQuery(e.target.value)} />
        </label>
        <ConsoleSelect label="时间范围" value={range} options={ranges} onChange={setRange} />
        <ConsoleSelect label="日志级别" value={level} options={levelOptions} onChange={(v) => {
          if (filter === "error") setFilter("all");
          setLevel(v);
        }} />
        <ConsoleSelect label="所属渠道" value={channel} options={channels} onChange={setChannel} />
      </div>
      <Tabs value={filter} onValueChange={(id) => { setFilter(id); if (id === "error") setLevel("all"); }} className="view-tabs"
        labels={{ scrollLeft: "向左浏览筛选项", scrollRight: "向右浏览筛选项" }}>
        <TabsList aria-label="日志类别" wrapperClassName="filter-tabs">
          {filters.map(({ id, name }) => <TabsTrigger value={id} key={id}>{name}</TabsTrigger>)}
        </TabsList>
        <TabsContent value={filter} className="tab-body">
          {live.historyError && <Trouble retry={reload}>{live.historyError}</Trouble>}
          {exportError && <Trouble retry={reload}>{exportError}</Trouble>}
          {filtered && <Button className="log-clear" size="sm" variant="ghost" onClick={reset}>清除筛选</Button>}
          {items.length ? <>
            <AgentActivity items={items} status="complete" defaultOpen
              summary={<span className="log-summary">
                {paused && <span>已暂停</span>}
                <strong>{matches.length} 条日志</strong>
                {!!errors && <span className="event-level" data-level="error">{errors} 错误</span>}
                {!!warnings && <span className="event-level" data-level="warn">{warnings} 警告</span>}
              </span>}
              maxHeight={Number.POSITIVE_INFINITY} className="panel log-panel" contentClassName="log-list" />
            {matches.length > shown && <Button size="sm" variant="outline" className="log-more"
              onClick={() => setShown(shown + pageSize)}>加载更多（{shown} / {matches.length}）</Button>}
          </>
            : live.historyLoading ? <Busy>正在载入日志</Busy>
              : !live.historyError && <EmptyState icon={<Activity size={23} />}
                title={filtered ? "没有符合条件的日志" : "暂无活动日志"} />}
        </TabsContent>
      </Tabs>
    </div>
  );
}
