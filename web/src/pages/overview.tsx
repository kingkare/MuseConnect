import { useState, type ReactNode } from "react";
import {
  AudioLines, CircleAlert, FlaskConical, RadioTower,
  RefreshCw, Server, ShieldCheck, SlidersHorizontal, Waypoints,
} from "lucide-react";
import { Button, ButtonLink } from "@/components/motion/button/base";
import { Badge, Busy, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { quotaStale, remaining, type Accounts } from "@/components/console/accounts";
import { useResource, type Resource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import { channelLabel, channelState, imChannels, imPlatforms } from "@/lib/channels";
import type { ChannelStatus, GatewayStatus, ImChannel, MuseAccount, Status } from "@/lib/contracts";
import { cookieStatus, stampLabel, timeLabel } from "@/lib/presentation";
import { ttsProviderLabels } from "@/lib/settings-fields";

type ChannelStatuses = ReadonlyMap<ChannelStatus["channel"], ChannelStatus>;

function SignalMap({ connected, channels }: { connected: boolean; channels: ChannelStatuses }) {
  const ports = imChannels.map((channel, index) => ({
    channel, y: 28 + 20 * index, active: connected && channelState(channels.get(channel)).id === "connected",
  }));
  return (
    <svg aria-hidden="true" viewBox="0 0 216 156" className="gateway-map" fill="none">
      <g className="map-guides">
        <path d="M8 26h200M8 52h200M8 78h200M8 104h200M8 130h200M30 12v132M56 12v132M82 12v132M108 12v132M134 12v132M160 12v132M186 12v132" />
        <circle cx="108" cy="78" r="43" />
        <circle cx="108" cy="78" r="64" strokeDasharray="2 6" />
      </g>
      <path className="map-signal" data-online={connected} d="M31 78h53" />
      {ports.map(({ channel, y, active }) => <g key={channel}>
        <path className="map-signal map-branch" data-online={active} d={`M131 78c23 0 23 ${y - 78} 41 ${y - 78}h14`} />
        <circle className="map-port" data-online={active} cx="186" cy={y} r="3.5" />
      </g>)}
      <rect className="map-node" x="84" y="54" width="47" height="48" />
      <path className="map-glyph" d="M94 78h10m0 0 9-9h7m-16 9 9 9h7" />
      <circle className="map-port" data-online={connected} cx="31" cy="78" r="3.5" />
    </svg>
  );
}

function Gateway({ gateway, channels, account, manage }: {
  gateway: GatewayStatus; channels: ChannelStatuses; account?: MuseAccount; manage: () => void;
}) {
  const cookie = cookieStatus(gateway);
  return (
    <section className="gateway-panel dark-theme" aria-labelledby="gateway-title">
      <div className="gateway-head">
        <span className="gateway-icon"><Server size={20} aria-hidden="true" /></span>
        <div>
          <h2 id="gateway-title">Muse 上游网关</h2>
          <div className="gateway-status-line">
            <span className="gateway-led" data-online={gateway.connected} />
            <span>{gateway.connected ? "已连接" : "未连接"}</span>
            {gateway.mock_mode && <span className="gateway-mode">Mock</span>}
          </div>
        </div>
      </div>
      <div className="gateway-main">
        <dl className="gateway-data">
          <div><dt>认证状态</dt><dd>{account?.expired ? "登录失效" : gateway.authenticated ? "已认证" : "未认证"}</dd></div>
          <div><dt>Cookie</dt><dd>{account?.expired ? "需更新" : cookie.label}</dd></div>
          <div><dt>VM ID</dt><dd className="technical">{gateway.vm_id || "—"}</dd></div>
          <div><dt>账号</dt><dd className="technical">{gateway.identity || "—"}</dd></div>
        </dl>
        <SignalMap connected={gateway.connected} channels={channels} />
      </div>
      {gateway.last_error && <div className="gateway-error" role="alert"><CircleAlert size={16} />{gateway.last_error}</div>}
      {account?.quota && <button type="button" className="gateway-quota" onClick={manage}>
        <span>{gateway.mock_mode ? "模拟周额度" : "本周剩余"}{quotaStale(account) ? "（上次）" : ""}</span>
        <span className="quota-track"><span style={{ width: `${account.quota.remaining_percent}%` }} /></span>
        <strong>{remaining(account)}</strong>
      </button>}
      {!account?.quota && account?.quota_error && <button type="button" className="gateway-quota" onClick={manage}>
        周额度读取失败，查看详情
      </button>}
      <div className="gateway-foot">
        <span>上次检查</span>
        {gateway.last_checked_at
          ? <time dateTime={gateway.last_checked_at} title={stampLabel(gateway.last_checked_at)}>{timeLabel(gateway.last_checked_at)}</time>
          : <span>尚未检查</span>}
      </div>
    </section>
  );
}

function channelMode(channel: ImChannel, status: ChannelStatus | undefined) {
  const { protocol } = imPlatforms[channel];
  if (channel !== "qq" || !status?.enabled) return protocol;
  const mode = typeof status.extra.mode === "string" ? status.extra.mode : status.detail;
  return /reverse|反向/i.test(mode) ? `${protocol}（反向 WebSocket）`
    : /forward|正向/i.test(mode) ? `${protocol}（正向 WebSocket）` : protocol;
}

function readableDetail(detail: string) {
  return detail.replace(/^disabled$/i, "").replace(/^reverse ws listening on\b/i, "监听")
    .replace(/^forward ws connected to\b/i, "已连接到");
}

function ChannelCard({ channel, status, action }: { channel: ImChannel; status?: ChannelStatus; action?: ReactNode }) {
  const { icon: Icon, label } = imPlatforms[channel];
  const state = channelState(status);
  const detail = status && readableDetail(status.detail);
  return (
    <section className="channel-panel panel">
      <div className="channel-line">
        <span className="icon-tile"><Icon size={19} aria-hidden="true" /></span>
        <div className="channel-identity"><h3>{label}</h3><span>{channelMode(channel, status)}</span></div>
        <Badge tone={state.tone}>{state.id === "waiting" ? "未连接" : state.label}</Badge>
      </div>
      {detail && <p className="channel-detail">{detail}</p>}
      {action && <div className="channel-actions">{action}</div>}
    </section>
  );
}

function TelegramCommandSync({ status, api, notify }: { status?: ChannelStatus; api: ConsoleApi; notify: Notify }) {
  const [syncing, setSyncing] = useState(false);
  const disabled = syncing || !status?.enabled || !status.connected;

  async function sync() {
    if (disabled) return;
    setSyncing(true);
    try {
      const result = await api.syncTelegramCommands();
      const synced = result.ok && result.synced;
      const scopes = result.scopes?.length ? "同步范围：" + result.scopes.join("、") : "";
      notify({
        title: synced ? "已同步 Telegram 命令" : "同步命令失败",
        description: [result.detail || (synced ? "" : "请稍后重试。"), scopes].filter(Boolean).join("，"),
        status: synced ? "success" : "error",
      });
    } catch (error) {
      notify({ title: "同步命令失败", description: errorText(error), status: "error" });
    } finally {
      setSyncing(false);
    }
  }

  return (
    <Button variant="outline" size="sm" className="action-button"
      disabled={disabled} aria-busy={syncing} onClick={() => void sync()}>
      <RefreshCw size={15} className={syncing ? "motion-safe:animate-spin" : ""} aria-hidden="true" />同步命令
    </Button>
  );
}

function DataRow({ name, children }: { name: string; children: ReactNode }) {
  return <div className="data-row"><dt>{name}</dt><dd>{children}</dd></div>;
}

const voiceMode = { auto: "跟随语音输入", on: "始终发送语音", off: "仅发送文字" };
type SettingsPage = "push" | "proxy" | "settings" | "cookie";
type GoToSettings = (page: SettingsPage) => void;

function SettingsLink({ page, go, children }: { page: SettingsPage; go: GoToSettings; children: ReactNode }) {
  return <ButtonLink href={`/${page}`} variant={page === "settings" ? "outline" : "ghost"} size="sm" className="action-button settings-overview-link"
    onClick={(event) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      go(page);
    }}>
    {children}
  </ButtonLink>;
}

function ImOverview({ channels, api, notify, go }: { channels: ChannelStatuses; api: ConsoleApi; notify: Notify; go: GoToSettings }) {
  const cards = imChannels.filter((channel) => channel === "telegram" || channels.get(channel)?.enabled);
  const disabled = imChannels.filter((channel) => !cards.includes(channel) && channels.has(channel));
  const unreported = imChannels.filter((channel) => !cards.includes(channel) && !channels.has(channel));
  const priority = (channel: ImChannel) => channels.get(channel)?.connected ? 0 : channels.get(channel)?.enabled ? 1 : 2;

  return <section className="overview-channels" aria-labelledby="overview-channels-title">
    <header className="overview-channels-header">
      <div className="section-heading"><Waypoints size={19} aria-hidden="true" /><h2 id="overview-channels-title">IM 接入渠道</h2></div>
      <SettingsLink page="settings" go={go}><SlidersHorizontal size={15} aria-hidden="true" />管理渠道</SettingsLink>
    </header>
    <div className="overview-channel-grid">
      {cards.sort((a, b) => priority(a) - priority(b)).map((channel) => <ChannelCard key={channel} channel={channel}
        status={channels.get(channel)} action={channel === "telegram" && <TelegramCommandSync status={channels.get(channel)} api={api} notify={notify} />} />)}
    </div>
    {([["未启用", disabled], ["未报告", unreported]] as const).map(([label, items]) => !!items.length && (
      <div className="overview-channel-summary" key={label} aria-label={label}>
        <span>{label}</span>
        <ul>{items.map((channel) => <li key={channel} title={imPlatforms[channel].label}>{imPlatforms[channel].tag}</li>)}</ul>
      </div>
    ))}
  </section>;
}

function Capabilities({ status, go }: { status: Status; go: GoToSettings }) {
  const { media, proxy } = status;
  const proxyEnabled = proxy?.enabled ?? status.proxy_configured;
  return (
    <div className="overview-lower">
      <section className="panel data-panel" aria-labelledby="multimodal-title">
        <div className="section-heading"><AudioLines size={19} /><h2 id="multimodal-title">多模态</h2></div>
        <dl>
          <DataRow name="语音识别">
            {media.stt_model && <span className="technical">{media.stt_model}</span>}
            <Badge tone={media.stt_configured ? "success" : "neutral"}>{media.stt_configured ? "已就绪" : "未配置"}</Badge>
          </DataRow>
          <DataRow name="语音合成">
            <Badge>{ttsProviderLabels[media.tts_provider ?? "edge"]}</Badge>
            <span className="technical">{media.tts_voice || "—"}</span>
            <span className="data-subtle">{voiceMode[media.tts_default_mode] ?? media.tts_default_mode}</span>
            {media.tts_configured === false && <Badge tone="warning">未配置</Badge>}
          </DataRow>
          <DataRow name="FFmpeg"><Badge tone={media.ffmpeg_available ? "success" : "neutral"}>
            {media.ffmpeg_available ? "可用" : "未就绪"}
          </Badge></DataRow>
        </dl>
      </section>
      <section className="panel data-panel" aria-labelledby="push-title">
        <div className="section-heading"><Waypoints size={19} /><h2 id="push-title">路由与推送</h2></div>
        <dl>
          <DataRow name="主动推送目标">
            <span>{status.push_targets.map(channelLabel).join("、") || "未配置"}</span>
            <SettingsLink page="push" go={go}>配置推送</SettingsLink>
          </DataRow>
          <DataRow name="网络代理">
            {proxy?.default_proxy_masked && <span className="technical data-subtle proxy-overview-address">{proxy.default_proxy_masked}</span>}
            <Badge tone={proxy?.proxy_only ? "warning" : proxyEnabled ? "success" : "neutral"}>
              {proxy?.proxy_only ? "仅走代理" : proxyEnabled ? "已启用" : "直连"}
            </Badge>
            <SettingsLink page="proxy" go={go}>配置代理</SettingsLink>
          </DataRow>
          <DataRow name="会话绑定"><span className="technical">{status.active_bindings_count}</span></DataRow>
        </dl>
      </section>
    </div>
  );
}

export function OverviewPage({ status, api, notify, go, accounts }: {
  status: Resource<Status>; api: ConsoleApi; notify: Notify; go: GoToSettings; accounts: Accounts;
}) {
  const account = accounts.current;
  const [triggering, setTriggering] = useState<"proactive" | "approval" | null>(null);
  const data = status.data;
  const channels = new Map(data?.channels.map((channel) => [channel.channel, channel]));
  // Status lists registered adapters; settings also report platforms with no adapter running.
  const missing = data ? imChannels.filter((channel) => !channels.has(channel)) : [];
  const settings = useResource(api.getSettings, missing.length > 0);
  const refreshing = status.loading || settings.loading || accounts.refreshing.has(api.accountId);
  for (const channel of missing) {
    const configured = settings.data?.channels[channel];
    if (configured) channels.set(channel, { channel, enabled: configured.enabled, connected: false, detail: "", extra: {} });
  }

  function refresh() {
    void status.refresh();
    if (account?.cookie_present) void accounts.quota(account.id);
    if (missing.length) void settings.refresh();
  }

  async function trigger(kind: "proactive" | "approval") {
    if (triggering) return;
    setTriggering(kind);
    try {
      await api.mock(kind);
      notify({ title: kind === "proactive" ? "已触发模拟主动推送" : "已触发模拟人工审批", status: "success" });
    } catch (error) {
      notify({ title: "触发失败", description: errorText(error), status: "error" });
    } finally {
      setTriggering(null);
    }
  }

  return (
    <div className="page overview-page">
      <PageHeading title="总览">
        {status.updatedAt && <span className="refreshed" title={stampLabel(status.updatedAt)}>
          更新于 <time dateTime={new Date(status.updatedAt).toISOString()}>{timeLabel(status.updatedAt)}</time>
        </span>}
        <Button variant="outline" size="sm" className="action-button" onClick={refresh} disabled={refreshing}>
          <RefreshCw size={15} className={refreshing ? "motion-safe:animate-spin" : ""} />刷新
        </Button>
      </PageHeading>
      {!!status.error && <Trouble retry={() => void status.refresh()}>{errorText(status.error, "读取网关状态失败。")}</Trouble>}
      {!data && status.loading && <Busy>正在读取网关状态</Busy>}
      {data && <>
        <Gateway gateway={data.gateway} channels={channels} account={account} manage={() => go("cookie")} />
        <ImOverview channels={channels} api={api} notify={notify} go={go} />
        <Capabilities status={data} go={go} />
        {data.mock_mode && (
          <section className="mock-tools" aria-labelledby="mock-title">
            <div className="mock-title"><FlaskConical size={18} /><h2 id="mock-title">Mock 调试工具</h2></div>
            <div className="mock-actions">
              <Button variant="outline" size="sm" className="action-button"
                disabled={triggering !== null} onClick={() => void trigger("proactive")}>
                <RadioTower size={15} />{triggering === "proactive" ? "正在触发…" : "触发模拟主动推送"}
              </Button>
              <Button variant="outline" size="sm" className="action-button"
                disabled={triggering !== null} onClick={() => void trigger("approval")}>
                <ShieldCheck size={15} />{triggering === "approval" ? "正在触发…" : "触发模拟人工审批"}
              </Button>
            </div>
          </section>
        )}
      </>}
    </div>
  );
}
