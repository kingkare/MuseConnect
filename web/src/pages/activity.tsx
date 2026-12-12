import { useMemo, useState } from "react";
import { Activity, AudioLines, CircleAlert, Globe, KeyRound, MessageSquare, RadioTower, ShieldCheck, Waypoints } from "lucide-react";
import { AgentActivity, type AgentActivityItem } from "@/components/agents/agent-activity";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { Busy, EmptyState, PageHeading, Trouble } from "@/components/console/primitives";
import { activityKey, type useLiveActivity } from "@/hooks/use-live-activity";
import type { ActivityEvent } from "@/lib/contracts";
import { channelLabel, dayLabel, stampLabel, timeLabel } from "@/lib/presentation";

const filters = [
  { id: "all", name: "全部" }, { id: "message", name: "消息" }, { id: "push", name: "推送" },
  { id: "approval", name: "审批" }, { id: "auth", name: "鉴权" }, { id: "error", name: "错误" },
] as const;
type Filter = typeof filters[number]["id"];
const kinds = {
  session: { label: "对话", icon: MessageSquare },
  message: { label: "消息", icon: MessageSquare },
  push: { label: "推送", icon: RadioTower },
  approval: { label: "审批", icon: ShieldCheck },
  auth: { label: "鉴权", icon: KeyRound },
  system: { label: "系统", icon: Activity },
  media: { label: "媒体", icon: AudioLines },
  channel: { label: "渠道", icon: Waypoints },
  network: { label: "网络", icon: Globe },
} as const;
const levels: Record<ActivityEvent["level"], string> = { info: "信息", warn: "警告", error: "错误", success: "成功" };

function LogEntry({ event }: { event: ActivityEvent }) {
  const kind = kinds[event.kind as keyof typeof kinds];
  const Icon = event.level === "error" ? CircleAlert : kind?.icon ?? Activity;
  const date = dayLabel(event.created_at);
  return (
    <article className="log-entry">
      <span className="event-icon" data-level={event.level}><Icon size={17} aria-hidden="true" /></span>
      <div className="event-content">
        <h3>{event.title}</h3>
        {event.detail && <p>{event.detail}</p>}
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

export function ActivityPage({ live }: { live: ReturnType<typeof useLiveActivity> }) {
  const [filter, setFilter] = useState<Filter>("all");
  const items = useMemo<AgentActivityItem[]>(() => live.events
    .filter((event) => filter === "all" || (filter === "error" ? event.level === "error" : event.kind === filter))
    .map((event) => ({ id: activityKey(event), type: "text", content: <LogEntry event={event} /> })), [live.events, filter]);

  return (
    <div className="page logs-page">
      <PageHeading title="实时日志" />
      <Tabs value={filter} onValueChange={setFilter} className="view-tabs"
        labels={{ scrollLeft: "向左浏览筛选项", scrollRight: "向右浏览筛选项" }}>
        <TabsList aria-label="日志类别" wrapperClassName="filter-tabs">
          {filters.map(({ id, name }) => <TabsTrigger value={id} key={id}>{name}</TabsTrigger>)}
        </TabsList>
        <TabsContent value={filter} className="tab-body">
          {live.historyError && <Trouble retry={() => live.reloadHistory.current()}>{live.historyError}</Trouble>}
          {items.length ? <AgentActivity items={items} status="complete" defaultOpen
            summary={`${items.length} 条事件`} maxHeight={Number.POSITIVE_INFINITY}
            className="panel log-panel" contentClassName="log-list" />
            : live.historyLoading ? <Busy>正在载入日志</Busy>
              : !live.historyError && <EmptyState icon={<Activity size={23} />}
                title={filter === "all" ? "暂无活动日志" : "没有符合条件的日志"} />}
        </TabsContent>
      </Tabs>
    </div>
  );
}
