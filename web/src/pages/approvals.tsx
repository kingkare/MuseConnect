import { useRef, useState } from "react";
import { Activity, CircleCheck, RefreshCw, ShieldCheck, Zap } from "lucide-react";
import { ApprovalCard, type ApprovalCardStatus } from "@/components/agents/approval-card";
import { Button } from "@/components/motion/button/base";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { Badge, Busy, EmptyState, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import type { Resource } from "@/hooks/use-resource";
import { ApiError, errorText, SERVICE_ACCOUNT, type ConsoleApi } from "@/lib/api";
import type { ActivityEvent, ApprovalChoice, ApprovalRequest } from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";

const statuses = {
  pending: "pending", approved: "approved", denied: "rejected", expired: "expired",
} as const satisfies Record<ApprovalRequest["status"], ApprovalCardStatus>;
const categories: Record<string, string> = { action: "操作", tool: "工具", email: "邮件", permission: "权限", mock: "模拟" };
const labels = { inputRequired: "待处理", submitting: "提交中", approved: "已批准", rejected: "已拒绝", expired: "已过期" };
const filters = [
  { id: "all", name: "全部" }, { id: "pending", name: "待处理" }, { id: "done", name: "已处理" },
] as const;
type ApprovalFilter = typeof filters[number]["id"];

const defaultChoices: ApprovalChoice[] = [
  { id: "approve", label: "批准", style: "primary" }, { id: "deny", label: "拒绝", style: "danger" },
];

function choiceLabel(choice: ApprovalChoice) {
  if (/^approve$/i.test(choice.label)) return "批准";
  if (/^deny$|^reject$/i.test(choice.label)) return "拒绝";
  return choice.label;
}

export function ApprovalsPage({ approvals, api, notify, onDecided, yoloMode, events, readFailures, showLogs, onModeChange }: {
  approvals: Resource<ApprovalRequest[]>;
  api: ConsoleApi;
  notify: Notify;
  yoloMode: boolean;
  readFailures: number;
  events: ActivityEvent[];
  showLogs: () => void;
  onModeChange: (enabled: boolean) => void;
  onDecided: (saved: ApprovalRequest) => void;
}) {
  const [filter, setFilter] = useState<ApprovalFilter>("all");
  const [processing, setProcessing] = useState<Record<string, string>>({});
  const [togglingYolo, setTogglingYolo] = useState(false);
  const locked = useRef(new Set<string>());
  const service = api.accountId === SERVICE_ACCOUNT;
  const yoloEnabled = service && yoloMode;
  const automated = events.filter((event) => event.kind === "approval" && event.metadata?.code?.startsWith("YOLO_")).slice(0, 20);
  const entries = approvals.data ?? [];
  const pending = entries.filter(({ status }) => status === "pending").length;
  const shown = entries
    .filter(({ status }) => filter === "all" || (status === "pending") === (filter === "pending"))
    .sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending")
      || Date.parse(b.created_at) - Date.parse(a.created_at));

  async function decide(approval: ApprovalRequest, choice: ApprovalChoice) {
    const id = approval.approval_id;
    if (locked.current.has(id)) return;
    locked.current.add(id);
    setProcessing((current) => ({ ...current, [id]: choice.id }));
    try {
      const { approval: saved } = await api.decide(id, choice.id);
      onDecided(saved);
      notify({
        title: saved.status === "approved" ? "审批已批准" : saved.status === "denied" ? "审批已拒绝" : "决定已提交",
        description: saved.title,
        status: "success",
      });
    } catch (error) {
      notify({ title: "提交决定失败", description: errorText(error), status: "error" });
      if (error instanceof ApiError && [404, 409].includes(error.status)) void approvals.refresh();
    } finally {
      locked.current.delete(id);
      setProcessing((current) => {
        const next = { ...current };
        delete next[id];
        return next;
      });
    }
  }

  async function toggleYolo() {
    if (togglingYolo) return;
    const next = !yoloEnabled;
    setTogglingYolo(true);
    try {
      const saved = await api.updateSettings({ muse: { yolo_mode: next } });
      onModeChange(saved.settings.muse.yolo_mode);
      notify({
        title: next ? "YOLO 自动审批已开启" : "YOLO 自动审批已关闭",
        description: next ? "服务账号的审批请求将全部自动放行。" : "后续审批请求将恢复人工确认。",
        status: "success",
      });
      setFilter("all");
    } catch (error) {
      notify({ title: "切换 YOLO 模式失败", description: errorText(error), status: "error" });
    } finally {
      setTogglingYolo(false);
    }
  }

  return (
    <div className="page approvals-page">
      <PageHeading title="审批管理">
        {yoloEnabled && <Badge tone="warning">YOLO 已开启</Badge>}
        {service && <Button variant={yoloEnabled ? "primary" : "outline"} size="sm" className="action-button"
          onClick={() => void toggleYolo()} disabled={togglingYolo} aria-pressed={yoloEnabled}>
          <Zap size={15} aria-hidden="true" />{yoloEnabled ? "关闭 YOLO" : "开启 YOLO"}
        </Button>}
        {yoloEnabled ? <Button variant="outline" size="sm" className="action-button" onClick={showLogs}>
          <Activity size={15} />查看日志
        </Button> : <Button variant="outline" size="sm" className="action-button" onClick={() => void approvals.refresh()} disabled={approvals.loading}>
          <RefreshCw size={15} className={approvals.loading ? "motion-safe:animate-spin" : ""} />刷新
        </Button>}
      </PageHeading>
      {yoloEnabled ? <>
        {readFailures > 0 && <div className="approval-retrying" role="status">
          <RefreshCw size={16} />审批服务暂未响应，YOLO 将自动重试。
        </div>}
        {automated.length ? <section className="panel auto-approvals">
          <h2>最近自动审批</h2>
          {automated.map((event) => <article key={event.id}>
            <div><strong>{event.title}</strong>{event.detail && <p>{event.detail}</p>}</div>
            <time dateTime={event.created_at}>{stampLabel(event.created_at)}</time>
          </article>)}
        </section> : !readFailures && <EmptyState icon={<ShieldCheck size={23} />} title="暂无自动审批记录" />}
      </> : <Tabs value={filter} onValueChange={setFilter} variant="segment" className="view-tabs">
        <TabsList aria-label="审批状态" wrapperClassName="filter-tabs">
          {filters.map(({ id, name }) => <TabsTrigger value={id} key={id}>
            {name}{id === "pending" && approvals.data ? <span className="filter-count">{pending}</span> : null}
          </TabsTrigger>)}
        </TabsList>
        <TabsContent value={filter} className="tab-body">
          {!!approvals.error && <Trouble retry={() => void approvals.refresh()}>{errorText(approvals.error, "读取审批失败。")}</Trouble>}
          {!approvals.data && approvals.loading && <Busy>正在读取审批</Busy>}
          {!approvals.error && approvals.data && !shown.length && <EmptyState icon={filter === "done" ? <ShieldCheck size={23} /> : <CircleCheck size={23} />}
            title={filter === "done" ? "暂无已处理审批" : filter === "pending" ? "没有待处理审批" : "暂无审批请求"} />}
          <div className="approval-list">
            {shown.map((approval) => {
              const selected = processing[approval.approval_id];
              const busy = selected !== undefined;
              const choices = approval.choices.length ? approval.choices : defaultChoices;
              return (
                <ApprovalCard key={approval.approval_id} className="approval-panel"
                  title={approval.title} description={approval.description} status={busy ? "submitting" : statuses[approval.status]}
                  labels={labels} metadata={
                    <div className="approval-meta">
                      <span>{categories[approval.category] ?? approval.category}</span>
                      <time dateTime={approval.created_at}>{stampLabel(approval.created_at)}</time>
                    </div>
                  } result={approval.description || <></>}
                  decisionActions={<div className="approval-actions">
                    {choices.map((choice) => (
                      <Button key={choice.id} size="sm" className="action-button"
                        variant={choice.style === "primary" ? "primary" : "outline"}
                        data-danger={choice.style === "danger" || undefined}
                        disabled={busy || !!approvals.error || togglingYolo} onClick={() => void decide(approval, choice)}>
                        {selected === choice.id ? "正在提交…" : choiceLabel(choice)}
                      </Button>
                    ))}
                  </div>} />
              );
            })}
          </div>
        </TabsContent>
      </Tabs>}
    </div>
  );
}
