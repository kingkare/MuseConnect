import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import {
  Activity, BellRing, CircleAlert, ListChecks, LoaderCircle,
  Plus, RadioTower, RefreshCw, Save, Send, SlidersHorizontal, Trash2, UsersRound, type LucideIcon,
} from "lucide-react";
import { AlertDialog } from "radix-ui";
import { Badge, Busy, Trouble, type Notify } from "@/components/console/primitives";
import { ConsoleSelect } from "@/components/console/select";
import { Button } from "@/components/motion/button/base";
import { Checkbox } from "@/components/motion/checkbox";
import { Input } from "@/components/motion/input";
import { useResource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import { channelLabel, channelState, imChannels, imPlatforms, isImChannel } from "@/lib/channels";
import type {
  ImChannel, ProactiveForwardMode, ProactivePushConfig, PushConfigResponse, PushResolvedTarget, PushRoute, PushSendResponse,
} from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";

const forwardModes = {
  all_unhandled: {
    label: "全部未处理消息", detail: "转发 Muse 主动推送、定时任务、延迟回复及网页/App 端产生的回复。",
  },
  proactive_only: {
    label: "仅纯主动推送", detail: "仅转发无引用对象的纯主动推送消息。",
  },
} satisfies Record<ProactiveForwardMode, { label: string; detail: string }>;
const forwardModeOptions = ["all_unhandled", "proactive_only"] as const;
const policyOptions = [
  { field: "include_admins", label: "自动包含管理员" },
  { field: "fallback_to_allowed", label: "无管理员时回退至白名单 / 活跃聊天" },
  { field: "watch_bound_sessions", label: "同步监听已绑定子对话" },
  { field: "include_source_prefix", label: "附加 [Muse 主动消息] 来源前缀" },
] as const;
const channelOptions = imChannels.map((value) => [value, imPlatforms[value].label] as const);
const scopeOptions = [["private", "私聊"], ["group", "群聊"]] as const;
type SendScope = ImChannel | "all" | "target";
const sendOptions: ReadonlyArray<readonly [SendScope, string]> = [
  ["all", "全部已开启 IM"],
  ...channelOptions.map(([value, label]) => [value, `仅 ${label}`] as const),
  ["target", "指定单个目标"],
];
const sourceLabels: Record<string, string> = {
  route: "自定义订阅", admin: "管理员", allowed_fallback: "自动回退",
};
const fieldClasses = { label: "push-field-label", field: "push-input-surface" };
const testNotice = "系统测试通知：Muse 主动推送通道已就绪";

type Policy = Omit<ProactivePushConfig, "routes">;
type PolicyPatch = Partial<Policy>;
type Address = Pick<PushRoute, "channel" | "scope" | "chat_id" | "thread_id">;
type AddressDraft = Omit<Address, "thread_id"> & { thread_id: string };
type Target = Omit<PushResolvedTarget, "source">;
type RouteEdit = { kind: "add" | "toggle" | "remove"; route: PushRoute };
type ConfigEdit = RouteEdit | { kind: "policy"; patch: PolicyPatch };

const emptyAddress: AddressDraft = { channel: "telegram", scope: "private", chat_id: "", thread_id: "" };
const changeLabels = {
  policy: { success: "推送配置已保存", failure: "保存推送配置失败" },
  add: { success: "已添加接收目标", failure: "添加接收目标失败" },
  toggle: { success: "订阅状态已更新", failure: "更新订阅状态失败" },
  remove: { success: "已删除接收目标", failure: "删除接收目标失败" },
};

function hasTopic({ channel, scope }: AddressDraft) {
  return (channel === "telegram" || channel === "feishu") && scope === "group";
}

function addressPayload(value: AddressDraft): Address {
  const topic = value.thread_id.trim();
  return {
    channel: value.channel, scope: value.scope, chat_id: value.chat_id.trim(),
    thread_id: hasTopic(value) ? (value.channel === "telegram" ? topic.replace(/^0+/, "") : topic) || null : null,
  };
}

function targetKey({ channel, scope, chat_id, thread_id }: Omit<Target, "label">) {
  return `${channel}:${scope}:${chat_id}${thread_id ? `:topic:${thread_id}` : ""}`;
}

function targetScope(target: Target) {
  return `${channelLabel(target.channel)} · ${target.scope === "group" ? "群聊" : "私聊"}`;
}

function targetName(target: Target) {
  return target.label || `${targetScope(target)} ${target.chat_id}${target.thread_id ? ` · 话题 ${target.thread_id}` : ""}`;
}

function policyPatch(saved: Policy, edits: PolicyPatch): PolicyPatch {
  const patch = { ...edits };
  for (const field of Object.keys(patch) as (keyof Policy)[]) {
    const value = patch[field];
    if (value === saved[field] || (Array.isArray(value)
      && value.length === saved.channels.length && value.every((channel) => saved.channels.includes(channel)))) {
      delete patch[field];
    }
  }
  return patch;
}

function editRoutes(routes: PushRoute[], { kind, route }: RouteEdit): PushRoute[] | string {
  if (kind === "add") {
    return routes.some((item) => item.route_id === route.route_id)
      ? "该会话已在自定义订阅列表中。"
      : [...routes, route];
  }
  if (!routes.some((item) => item.route_id === route.route_id)) return "该订阅已移除，列表已刷新。";
  return kind === "remove" ? routes.filter((item) => item.route_id !== route.route_id)
    : routes.map((item) => item.route_id === route.route_id ? { ...item, enabled: !route.enabled } : item);
}

function ActionIcon({ icon: Icon, busy }: { icon: LucideIcon; busy?: boolean }) {
  return busy ? <LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden="true" />
    : <Icon size={15} aria-hidden="true" />;
}

function PushToggle({ label, accessibleName, checked, disabled, compact, onChange }: {
  label: string; accessibleName?: string; checked: boolean; disabled: boolean; compact?: boolean;
  onChange: (value: boolean) => void;
}) {
  return <Button role="switch" variant="ghost" className={compact ? "push-switch push-switch-compact" : "push-switch"}
    aria-label={accessibleName} aria-checked={checked} disabled={disabled} onClick={() => onChange(!checked)}>
    <span>{label}</span><span className="push-switch-track" aria-hidden="true"><span /></span>
  </Button>;
}

function PushSnapshot({ data }: { data: PushConfigResponse }) {
  const { config, channels, watcher, resolved_targets: targets } = data;
  const selected = config.channels;
  return (
    <section className="info-snapshot push-snapshot" aria-label="推送运行状态">
      <dl className="panel info-kpi-grid">
        <div className="info-kpi">
          <dt><BellRing size={16} aria-hidden="true" />转发状态</dt>
          <dd><div className="push-state-badges">
            <Badge tone={config.enabled ? "success" : "neutral"}>{config.enabled ? "已开启" : "已暂停"}</Badge>
            <Badge>{forwardModes[config.forward_mode].label}</Badge>
          </div></dd>
        </div>
        <div className="info-kpi">
          <dt><RadioTower size={16} aria-hidden="true" />已开启转发渠道</dt>
          <dd>
            {selected.length ? <ul className="push-channel-value">
              {selected.map((channel) => <li key={channel}>{channelLabel(channel)}</li>)}
            </ul> : <span className="info-kpi-value">未选择</span>}
            {!!selected.length && <p className="info-kpi-detail">{channels.filter(({ channel, enabled, connected }) => selected.includes(channel) && enabled && connected).length} 个在线</p>}
          </dd>
        </div>
        <div className="info-kpi">
          <dt><UsersRound size={16} aria-hidden="true" />有效接收目标数</dt>
          <dd><span className="info-kpi-value">{targets.length}</span></dd>
        </div>
        <div className="info-kpi">
          <dt><Activity size={16} aria-hidden="true" />监听与统计</dt>
          <dd>
            <div className="push-watch-counts">
              <span>监听 <strong>{watcher.watched_sessions}</strong> 个会话</span>
              <span>累计转发 <strong>{watcher.forwarded_count}</strong> 条</span>
            </div>
            <p className="info-kpi-detail">{watcher.last_poll_at
              ? <>最近检测 <time className="technical" dateTime={watcher.last_poll_at}>{stampLabel(watcher.last_poll_at)}</time></>
              : "尚未检测"}</p>
          </dd>
        </div>
      </dl>
    </section>
  );
}

function PolicyPanel({ data, busy, saving, onSave }: {
  data: PushConfigResponse; busy: boolean; saving: boolean; onSave: (patch: PolicyPatch) => Promise<boolean>;
}) {
  const saved = data.config;
  const [edits, setEdits] = useState<PolicyPatch>({});
  const patch = policyPatch(saved, edits);
  const draft = { ...saved, ...patch };
  const dirty = Object.keys(patch).length > 0;

  // Refreshes and route saves keep any policy fields that still differ from the server.
  useEffect(() => {
    setEdits((current) => Object.keys(current).length ? policyPatch(saved, current) : current);
  }, [saved]);

  function change<K extends keyof Policy>(field: K, value: Policy[K]) {
    setEdits((current) => policyPatch(saved, { ...current, [field]: value }));
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (dirty && !busy && await onSave(patch)) setEdits({});
  }

  return (
    <section className="panel push-panel" aria-labelledby="push-policy-title">
      <div className="section-heading">
        <SlidersHorizontal size={19} aria-hidden="true" /><h2 id="push-policy-title">转发策略与 IM 渠道</h2>
      </div>
      <form className="push-form" onSubmit={save}>
        <div className="push-policy-grid">
          <div className="push-policy-column">
            <PushToggle label="开启 Muse 主动消息自动转发" checked={draft.enabled} disabled={busy}
              onChange={(enabled) => change("enabled", enabled)} />
            <ul className="push-channel-list" aria-label="IM 转发渠道">
              {imChannels.map((channel) => {
                const diagnostic = data.channels.find((item) => item.channel === channel);
                const { label: name, icon: Icon } = imPlatforms[channel];
                const state = channelState(diagnostic);
                return <li className="push-channel" key={channel}>
                  <div className="push-channel-line">
                    <span className="icon-tile"><Icon size={16} aria-hidden="true" /></span>
                    <div className="push-channel-name">
                      <h3>{name}</h3>
                      <div className="push-channel-meta">
                        <Badge tone={state.tone}>{state.id === "waiting" ? "未连接" : state.label}</Badge>
                        {diagnostic && <span>{diagnostic.resolved_targets_count} 个目标</span>}
                      </div>
                    </div>
                    <PushToggle label="转发" accessibleName={`${name} 转发`} compact
                      checked={draft.channels.includes(channel)} disabled={busy}
                      onChange={(enabled) => change("channels", enabled
                        ? [...draft.channels, channel]
                        : draft.channels.filter((value) => value !== channel))} />
                  </div>
                  {diagnostic?.warning && <div className="proxy-callout push-channel-warning">
                    <CircleAlert size={16} aria-hidden="true" /><span>{diagnostic.warning}</span>
                  </div>}
                </li>;
              })}
            </ul>
          </div>
          <div className="push-policy-column">
            <fieldset className="push-modes" disabled={busy}>
              <legend className="push-field-label">转发范围</legend>
              <div className="push-mode-options">
                {forwardModeOptions.map((mode) => (
                  <label key={mode}>
                    <input type="radio" name="push-forward-mode" value={mode} checked={draft.forward_mode === mode}
                      onChange={() => change("forward_mode", mode)} />
                    <span><strong>{forwardModes[mode].label}{mode === "all_unhandled" && "（推荐）"}</strong>
                      <small>{forwardModes[mode].detail}</small></span>
                  </label>
                ))}
              </div>
            </fieldset>
            <div className="push-policy-options">
              {policyOptions.map(({ field, label }) => (
                <PushToggle key={field} label={label} checked={draft[field]} disabled={busy}
                  onChange={(value) => change(field, value)} />
              ))}
            </div>
          </div>
        </div>
        <div className="push-form-actions push-policy-actions">
          <span role="status">{dirty && <Badge tone="warning">未保存更改</Badge>}</span>
          <Button type="submit" className="action-button" disabled={busy || !dirty} aria-busy={saving}>
            <ActionIcon icon={Save} busy={saving} />保存配置
          </Button>
        </div>
      </form>
    </section>
  );
}

function AddressFields({ value, busy, onChange, children }: {
  value: AddressDraft; busy: boolean; onChange: (value: AddressDraft) => void; children?: ReactNode;
}) {
  const update = (patch: Partial<AddressDraft>) => {
    const next = { ...value, ...patch };
    onChange(next.channel === value.channel && hasTopic(next) ? next : { ...next, thread_id: "" });
  };
  const telegramTopic = value.channel === "telegram";
  return (
    <div className="push-address-fields">
      <ConsoleSelect label="渠道" value={value.channel} options={channelOptions} disabled={busy}
        onChange={(channel) => update({ channel })} />
      <ConsoleSelect label="会话范围" value={value.scope} options={scopeOptions} disabled={busy}
        onChange={(scope) => update({ scope })} />
      <Input label="Chat ID" required value={value.chat_id} readOnly={busy} placeholder="用户 ID 或群号"
        autoComplete="off" autoCapitalize="off" spellCheck={false} pattern="[^:]+"
        title="请输入有效的聊天 ID" classNames={fieldClasses} onChange={(chat_id) => update({ chat_id })} />
      {hasTopic(value) && <Input label="话题 ID（选填）" value={value.thread_id} readOnly={busy}
        inputMode={telegramTopic ? "numeric" : undefined} autoComplete="off" spellCheck={false}
        pattern={telegramTopic ? "\\s*(?:\\d*[1-9]\\d*)?\\s*" : "\\s*(?:[^:\\s]+)?\\s*"}
        title={telegramTopic ? "请输入正整数话题 ID" : "请输入飞书话题 ID"}
        classNames={fieldClasses} onChange={(thread_id) => update({ thread_id })} />}
      {children}
    </div>
  );
}

function TargetIdentity({ target }: { target: Target }) {
  const scope = targetScope(target);
  return <div className="push-target">
    <strong>{target.label || scope}</strong>
    <p>
      {target.label && <span>{scope}</span>}
      <code className="technical">{target.chat_id}</code>
      {target.thread_id && <span>话题 <code className="technical">{target.thread_id}</code></span>}
    </p>
  </div>;
}

function RemoveRoute({ route, busy, onRemove }: { route: PushRoute; busy: boolean; onRemove: () => void }) {
  return <AlertDialog.Root>
    <AlertDialog.Trigger asChild>
      <Button variant="ghost" size="icon" className="push-remove" disabled={busy}
        aria-label={`删除订阅 ${targetName(route)}`} title="删除订阅"><Trash2 size={16} aria-hidden="true" /></Button>
    </AlertDialog.Trigger>
    <AlertDialog.Portal>
      <AlertDialog.Overlay className="proxy-dialog-overlay" />
      <AlertDialog.Content className="panel proxy-dialog">
        <AlertDialog.Title>删除自定义订阅？</AlertDialog.Title>
        <AlertDialog.Description>{targetName(route)}</AlertDialog.Description>
        <div className="proxy-dialog-actions">
          <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
          <AlertDialog.Action asChild><Button className="action-button" onClick={onRemove}>删除订阅</Button></AlertDialog.Action>
        </div>
      </AlertDialog.Content>
    </AlertDialog.Portal>
  </AlertDialog.Root>;
}

function RecipientPanel({ data, busy, adding, onEdit }: {
  data: PushConfigResponse; busy: boolean; adding: boolean; onEdit: (edit: RouteEdit) => Promise<boolean>;
}) {
  const [address, setAddress] = useState(emptyAddress);
  const [label, setLabel] = useState("");
  const { config, resolved_targets: targets } = data;

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = addressPayload(address);
    if (!target.chat_id || busy) return;
    if (await onEdit({ kind: "add", route: { ...target, route_id: targetKey(target), label: label.trim(), enabled: true } })) {
      setAddress({ ...address, chat_id: "", thread_id: "" });
      setLabel("");
    }
  }

  return (
    <section className="panel push-panel" aria-labelledby="push-targets-title">
      <div className="section-heading">
        <UsersRound size={19} aria-hidden="true" /><h2 id="push-targets-title">接收目标管理</h2>
      </div>
      <form className="push-form" onSubmit={add}>
        <AddressFields value={address} busy={busy} onChange={setAddress}>
          <Input label="备注名称（选填）" className="push-route-label" value={label} readOnly={busy}
            classNames={fieldClasses} onChange={setLabel} />
        </AddressFields>
        <div className="push-form-actions push-add-actions">
          <p className="push-support">也可在机器人会话中发送 <code>/push here</code>，订阅当前会话。</p>
          <Button type="submit" className="action-button" disabled={busy || !address.chat_id.trim()} aria-busy={adding}>
            <ActionIcon icon={Plus} busy={adding} />添加目标
          </Button>
        </div>
      </form>
      <div className="push-target-lists">
        <div>
          <h3 id="push-subscriptions-title">自定义订阅</h3>
          {config.routes.length ? (
            <ul className="push-records" aria-labelledby="push-subscriptions-title">
              {config.routes.map((route) => (
                <li className="push-record" key={route.route_id}>
                  <TargetIdentity target={route} />
                  <div className="push-record-actions">
                    <PushToggle label={route.enabled ? "已启用" : "已停用"} accessibleName={`启用订阅 ${targetName(route)}`}
                      compact checked={route.enabled} disabled={busy} onChange={() => void onEdit({ kind: "toggle", route })} />
                    <RemoveRoute route={route} busy={busy} onRemove={() => void onEdit({ kind: "remove", route })} />
                  </div>
                </li>
              ))}
            </ul>
          ) : <p className="push-list-empty">暂无自定义订阅</p>}
        </div>
        <div>
          <h3 id="push-resolved-title">当前生效的全部接收目标</h3>
          {targets.length ? (
            <ul className="push-records" aria-labelledby="push-resolved-title">
              {targets.map((target) => (
                <li className="push-record" key={targetKey(target)}>
                  <TargetIdentity target={target} />
                  <Badge>{sourceLabels[target.source] ?? target.source}</Badge>
                </li>
              ))}
            </ul>
          ) : <p className="push-list-empty">暂无有效接收目标</p>}
        </div>
      </div>
    </section>
  );
}

function DeliveryResults({ result }: { result: PushSendResponse }) {
  return <div className="push-deliveries">
    <div className="push-delivery-summary" role="status">
      <h3 id="push-delivery-title">送达结果</h3>
      <span>成功 {result.sent_count} 条 · 失败 {result.failed_count} 条</span>
    </div>
    <ul className="push-records" aria-labelledby="push-delivery-title">
      {result.deliveries.map((delivery) => (
        <li className="push-record" key={targetKey(delivery)}>
          <TargetIdentity target={delivery} />
          <Badge tone={delivery.ok ? "success" : "danger"}>{delivery.ok ? "已送达" : "发送失败"}</Badge>
          {!delivery.ok && <p className="push-delivery-error">{delivery.error || "渠道未返回失败详情。"}</p>}
        </li>
      ))}
    </ul>
  </div>;
}

function SendPanel({ api, notify }: { api: ConsoleApi; notify: Notify }) {
  const [scope, setScope] = useState<SendScope>("all");
  const [address, setAddress] = useState(emptyAddress);
  const [text, setText] = useState("");
  const [includePrefix, setIncludePrefix] = useState(false);
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<PushSendResponse>();
  const [error, setError] = useState("");
  const target = scope === "target" ? addressPayload(address) : null;
  const canSend = !sending && !!text.trim() && (target === null || !!target.chat_id);

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSend) return;
    setSending(true);
    setError("");
    setResult(undefined);
    try {
      const response = await api.sendPushMessage({
        text: text.trim(),
        channels: isImChannel(scope) ? [scope] : null,
        include_prefix: includePrefix,
        target,
      });
      setResult(response);
      const complete = response.ok && response.failed_count === 0;
      if (complete) setText("");
      notify({
        title: complete ? "通知已发送" : response.sent_count ? "部分通知发送失败" : "通知发送失败",
        description: `成功 ${response.sent_count} 条 · 失败 ${response.failed_count} 条`,
        status: complete ? "success" : "error",
      });
    } catch (failure) {
      const message = errorText(failure, "发送通知失败，请重试。");
      setError(message);
      notify({ title: "通知发送失败", description: message, status: "error" });
    } finally {
      setSending(false);
    }
  }

  return (
    <section className="panel push-panel" aria-labelledby="push-send-title">
      <div className="section-heading"><Send size={19} aria-hidden="true" /><h2 id="push-send-title">主动发送 / 测试通知</h2></div>
      <form className="push-form" onSubmit={send}>
        <div className="push-send-grid">
          <div className="push-send-controls">
            <ConsoleSelect label="发送范围" value={scope} options={sendOptions} disabled={sending} onChange={setScope} />
            {scope === "target" && <AddressFields value={address} busy={sending} onChange={setAddress} />}
          </div>
          <div className="push-message">
            <div className="push-message-heading">
              <label htmlFor="push-message-text" className="push-field-label">通知内容</label>
              <Button variant="ghost" size="sm" className="action-button" disabled={sending}
                onClick={() => setText((current) => current.trim() ? current.trimEnd() + "\n\n" + testNotice : testNotice)}>
                填入测试通知
              </Button>
            </div>
            <textarea id="push-message-text" rows={4} required value={text} readOnly={sending}
              onChange={(event) => setText(event.target.value)} />
            <div className="push-form-actions push-send-actions">
              <Checkbox label="附加来源前缀" checked={includePrefix} disabled={sending} onCheckedChange={setIncludePrefix} />
              <Button type="submit" className="action-button" disabled={!canSend} aria-busy={sending}>
                <ActionIcon icon={Send} busy={sending} />立即发送
              </Button>
            </div>
          </div>
        </div>
        {error && <Trouble>{error}</Trouble>}
      </form>
      {result && <DeliveryResults result={result} />}
    </section>
  );
}

export function PushPage({ api, notify, onUpdated }: { api: ConsoleApi; notify: Notify; onUpdated: () => void }) {
  const { data, loading, error, refresh, update } = useResource(api.getPushConfig);
  const [operation, setOperation] = useState<ConfigEdit["kind"] | "poll">();
  const busy = loading || !!operation;

  async function save(edit: ConfigEdit) {
    if (busy) return false;
    setOperation(edit.kind);
    const labels = changeLabels[edit.kind];
    try {
      let patch: Partial<ProactivePushConfig>;
      if (edit.kind === "policy") {
        patch = edit.patch;
      } else {
        // Read the current subscriptions before replacing the array: /push here can add routes outside the console.
        const latest = await api.getPushConfig();
        const routes = editRoutes(latest.config.routes, edit);
        if (typeof routes === "string") {
          update(() => latest);
          notify({ title: labels.failure, description: routes, status: "error" });
          return false;
        }
        patch = { routes };
      }
      const response = await api.updatePushConfig(patch);
      update(() => response);
      onUpdated();
      notify({ title: labels.success, status: "success" });
      return true;
    } catch (failure) {
      notify({ title: labels.failure, description: errorText(failure), status: "error" });
      return false;
    } finally {
      setOperation(undefined);
    }
  }

  async function poll() {
    if (busy) return;
    setOperation("poll");
    try {
      const result = await api.pollPushNow();
      notify({
        title: result.ok ? "检测完成" : "检测失败",
        description: result.ok ? `本次转发 ${result.forwarded} 条 · 监听 ${result.watched_sessions} 个会话`
          : result.error || "请稍后重试。",
        status: result.ok ? "success" : "error",
      });
      await refresh();
    } catch (failure) {
      notify({ title: "检测失败", description: errorText(failure), status: "error" });
    } finally {
      setOperation(undefined);
    }
  }

  return (
    <div className="page push-page">
      <header className="page-heading push-heading">
        <div>
          <h1>主动推送</h1>
          <p>自动将 Muse 主动消息、定时任务输出与子对话通知转发至已开启的 IM 渠道，或直接主动下发通知。</p>
        </div>
        <div className="page-actions">
          <Button variant="outline" size="sm" className="action-button" disabled={busy || !data}
            aria-busy={operation === "poll"} onClick={() => void poll()}>
            <ActionIcon icon={RadioTower} busy={operation === "poll"} />立即检测一次
          </Button>
          <Button variant="outline" size="sm" className="action-button" disabled={busy} aria-busy={loading}
            onClick={() => void refresh()}>
            <RefreshCw size={15} className={loading ? "motion-safe:animate-spin" : ""} aria-hidden="true" />刷新
          </Button>
        </div>
      </header>
      <div className="push-sections">
        {!!error && <Trouble retry={busy ? undefined : () => void refresh()}>{errorText(error, "读取推送配置失败。")}</Trouble>}
        {!data && loading && <Busy>正在读取推送配置</Busy>}
        {data && <>
          <PushSnapshot data={data} />
          {data.watcher.last_error && <Trouble>最近检测失败：{data.watcher.last_error}</Trouble>}
          <PolicyPanel data={data} busy={busy} saving={operation === "policy"} onSave={(patch) => save({ kind: "policy", patch })} />
          <RecipientPanel data={data} busy={busy} adding={operation === "add"} onEdit={save} />
          <SendPanel api={api} notify={notify} />
        </>}
      </div>
    </div>
  );
}
