export type ImChannel = "qq" | "qq_bot" | "telegram" | "feishu" | "dingtalk" | "discord";
export type ChannelType = ImChannel | "web";
export type SessionId = string | null;
export type TtsProvider = "edge" | "cartesia" | "openai" | "elevenlabs" | "custom";
export type CompatMode = "side" | "main" | "ephemeral";

export interface Health {
  ok: boolean;
  auth_required: boolean;
  mock_mode: boolean;
  version: string;
}

export interface GatewayStatus {
  connected: boolean;
  authenticated: boolean;
  mock_mode: boolean;
  vm_id: string;
  identity: string;
  last_error: string | null;
  cookie_present: boolean;
  last_checked_at: string | null;
}

export interface MuseQuota {
  plan: string;
  used_percent: number;
  remaining_percent: number;
  resets_at: string | null;
  topup_balance: number | null;
  topup_total: number | null;
  checked_at: string;
}

export interface MuseAccount {
  id: string;
  is_service: boolean;
  yolo_mode: boolean;
  expired: boolean;
  connected: boolean | null;
  label: string;
  vm_id: string;
  identity: string;
  authenticated: boolean | null;
  cookie_present: boolean;
  last_checked_at: string | null;
  quota: MuseQuota | null;
  quota_history: MuseQuota[];
  quota_error: string;
}

export interface AccountRouting {
  revision: string;
  service: string;
  channels: Partial<Record<ImChannel, string>>;
  keys: { id: string; position: number; account: string | null }[];
}

export interface RoutingChange {
  revision: string;
  service?: string;
  channels?: Partial<Record<ImChannel, string | null>>;
  keys?: Record<string, string | null>;
}

export interface LoginOptions {
  mode: "chrome" | "edge" | "embedded" | "docker" | "mock" | "off";
  error: string;
}

export interface LoginProgress {
  phase: "opening" | "waiting" | "checking" | "ready" | "failed" | "cancelled";
  remaining: number;
  error: string;
  identity?: string;
  vm_id?: string;
}

export interface ChannelStatus {
  channel: ChannelType;
  enabled: boolean;
  connected: boolean;
  detail: string;
  extra: Record<string, unknown>;
}

type ImAccessSettings = {
  enabled: boolean;
  admin_users: string;
  allowed_users: string;
  allowed_groups: string;
};

export interface SettingsView {
  source: "env" | "runtime";
  secret_mask: string;
  channels: {
    qq: ImAccessSettings & {
      mode: "reverse" | "forward";
      forward_ws_url: string;
      access_token: string;
      has_access_token: boolean;
    };
    qq_bot: ImAccessSettings & {
      mode: "websocket" | "webhook";
      sandbox: boolean;
      app_id: string;
      client_secret: string;
      has_client_secret: boolean;
      webhook_path: string;
    };
    telegram: ImAccessSettings & {
      bot_token: string;
      has_bot_token: boolean;
      sync_commands: boolean;
      reactions_enabled: boolean;
      reaction_approvals: boolean;
      parse_mode: "HTML" | "PLAIN";
    };
    feishu: ImAccessSettings & {
      mode: "long_connection" | "webhook";
      domain: "feishu" | "lark";
      app_id: string;
      app_secret: string;
      has_app_secret: boolean;
      verification_token: string;
      has_verification_token: boolean;
      encrypt_key: string;
      has_encrypt_key: boolean;
      webhook_path: string;
    };
    dingtalk: ImAccessSettings & {
      client_id: string;
      client_secret: string;
      has_client_secret: boolean;
      robot_code: string;
    };
    discord: ImAccessSettings & {
      bot_token: string;
      has_bot_token: boolean;
    };
  };
  voice: {
    stt_api_base_url: string;
    stt_api_key: string;
    has_stt_api_key: boolean;
    stt_model: string;
    stt_language: string;
    tts_provider: TtsProvider;
    tts_api_base_url: string;
    tts_api_key: string;
    has_tts_api_key: boolean;
    tts_model: string;
    tts_language: string;
    tts_voice: string;
    tts_rate: string;
    tts_default_mode: "auto" | "on" | "off";
    tts_cartesia_version: string;
    tts_custom_headers: string;
    tts_custom_body: string;
  };
  muse: {
    interject_enabled: boolean;
    yolo_mode: boolean;
    watch_interval_sec: number;
    reply_timeout_sec: number;
    reply_quiet_sec: number;
    media_quiet_sec: number;
  };
  acp: {
    enabled: boolean;
    default_mode: "local_coding" | "cloud_muse";
    approval_mode: "ask" | "read_only" | "auto";
    allow_outside_cwd: boolean;
    project_instructions: boolean;
    persist_sessions: boolean;
    compact_threshold_chars: number;
    warm_pool_size: number;
  };
  update: { repo: string };
  api: {
    enabled: boolean;
    keys: string;
    has_keys: boolean;
    default_mode: CompatMode;
    tools_enabled: boolean;
    max_prompt_chars: number;
    side_idle_hours: number;
    files_enabled: boolean;
    file_max_bytes: number;
    file_total_bytes: number;
    file_ttl_hours: number;
    conversations_enabled: boolean;
    lock_timeout_sec: number;
    tool_validation: boolean;
    tool_repair_retries: number;
    rate_limit_per_min: number;
    max_concurrency: number;
    retry_max: number;
  };
}

export interface SettingsUpdateResponse {
  ok: boolean;
  reloaded_sections: string[];
  settings: SettingsView;
  channel_statuses: ChannelStatus[];
}

export interface TTSTestResponse {
  ok: boolean;
  provider: TtsProvider;
  model: string;
  voice: string;
  mime_type?: string | null;
  size_bytes?: number | null;
  duration_ms: number;
  audio_url?: string | null;
  error?: string | null;
  auth_failed?: boolean;
}

export interface AboutInfo {
  name: string;
  version: string;
  description: string;
  license: string;
  repo_url: string;
  releases_url: string;
  python_version: string;
  muse_cli_version: string;
  ffmpeg_available: boolean;
  mock_mode: boolean;
  uptime_seconds: number;
  started_at: string;
  enabled_channels: ImChannel[];
  connected_channels: ImChannel[];
}

export interface UpdateCheckResult {
  current_version: string;
  latest_version: string | null;
  has_update: boolean;
  release_url: string;
  release_name: string;
  published_at: string | null;
  release_notes: string;
  checked_at: string;
  error: string | null;
}

export interface TelegramSyncCommandsResponse {
  ok: boolean;
  synced: boolean;
  detail: string;
  scopes?: string[];
}

export type ProactiveForwardMode = "all_unhandled" | "proactive_only";

export interface PushRoute {
  route_id: string;
  channel: ImChannel;
  chat_id: string;
  scope: "private" | "group";
  thread_id: string | null;
  label: string;
  enabled: boolean;
}

export interface ProactivePushConfig {
  enabled: boolean;
  channels: ImChannel[];
  routes: PushRoute[];
  include_admins: boolean;
  fallback_to_allowed: boolean;
  forward_mode: ProactiveForwardMode;
  watch_bound_sessions: boolean;
  include_source_prefix: boolean;
}

export interface PushChannelDiagnostic {
  channel: ImChannel;
  enabled: boolean;
  connected: boolean;
  push_enabled: boolean;
  resolved_targets_count: number;
  admin_count: number;
  route_count: number;
  warning: string | null;
}

export interface PushResolvedTarget {
  channel: ImChannel;
  scope: string;
  chat_id: string;
  thread_id: string | null;
  label: string;
  source: string;
}

export interface PushWatcherStats {
  poll_interval_sec: number;
  last_poll_at: string | null;
  last_error: string | null;
  watched_sessions: number;
  forwarded_count: number;
}

export interface PushConfigResponse {
  config: ProactivePushConfig;
  channels: PushChannelDiagnostic[];
  resolved_targets: PushResolvedTarget[];
  watcher: PushWatcherStats;
  persisted: boolean;
}

export interface PushDeliveryItem {
  channel: ImChannel;
  scope: string;
  chat_id: string;
  thread_id: string | null;
  label: string;
  source: string;
  ok: boolean;
  error: string | null;
}

export interface PushSendRequest {
  text: string;
  channels?: ImChannel[] | null;
  route_ids?: string[] | null;
  include_prefix?: boolean;
  target?: {
    channel: ImChannel;
    scope: "private" | "group";
    chat_id: string;
    thread_id?: string | null;
  } | null;
}

export interface PushSendResponse {
  ok: boolean;
  sent_count: number;
  failed_count: number;
  deliveries: PushDeliveryItem[];
}

export interface PushPollNowResponse {
  ok: boolean;
  forwarded: number;
  watched_sessions: number;
  last_poll_at: string | null;
  error: string | null;
}

export interface AcpRemoteThread {
  account_id: string;
  session_id: string;
  title: string;
  created_at: string;
  last_used_at: string;
  turn_count: number;
}

export interface AcpStatusResponse {
  enabled: boolean;
  default_mode: string;
  approval_mode: string;
  allow_outside_cwd: boolean;
  persist_sessions: boolean;
  warm_pool_size: number;
  compact_threshold_chars: number;
  gateway_authenticated: boolean;
  mock_mode: boolean;
  active_remote_threads: AcpRemoteThread[];
  local_cli_command: string;
  remote_bridge_endpoint: string;
}

export interface AcpCleanupResponse {
  ok: boolean;
  removed: number;
}

export interface CompatSession {
  conversation_key: string;
  conversation_id: string;
  session_id: SessionId;
  mode: "side" | "main";
  title: string;
  client: string;
  model: string;
  protocol: "openai" | "anthropic" | "responses";
  turns: number;
  created_at: string;
  last_used_at: string;
}

export interface CompatStatus {
  enabled: boolean;
  default_mode: CompatMode;
  tools_enabled: boolean;
  keys_configured: boolean;
  admin_token_configured: boolean;
  models: { id: string; mode: CompatMode | "default"; description: string }[];
  endpoints: string[];
  sessions: CompatSession[];
  files: { count: number; bytes: number };
  stats: {
    requests_total: number;
    active_requests: number;
    errors_total: number;
    rate_limited_total: number;
    retried_total: number;
  };
}

export interface CompatCleanupResponse {
  ok: boolean;
  removed: number;
  files_removed: number;
}

export type ProxyScope = "muse" | "telegram" | "stt" | "tts" | "onebot_media";
export type ProxyRouteMode = "default" | "direct" | "custom";

export interface ProxyServiceRuleView {
  mode: ProxyRouteMode;
  url_masked: string;
  has_auth: boolean;
  effective_action: "proxy" | "direct" | "blocked";
  effective_proxy_masked: string;
  note: string;
}

export interface ProxyStatusSummary {
  enabled: boolean;
  proxy_only: boolean;
  default_proxy_masked: string;
  source: "env" | "runtime";
}

export interface ProxyConfigView extends ProxyStatusSummary {
  default_has_auth: boolean;
  no_proxy: string;
  services: Record<ProxyScope, ProxyServiceRuleView>;
}

export interface ProxyServiceUpdate {
  mode?: ProxyRouteMode;
  url?: string;
}

export interface ProxyUpdateRequest {
  enabled: boolean;
  proxy_only?: boolean;
  default_proxy?: string;
  no_proxy?: string;
  services?: Partial<Record<ProxyScope, ProxyServiceUpdate>>;
}

export interface ProxyProbeResult {
  scope: string;
  label: string;
  target_url: string;
  ok: boolean;
  via_proxy: boolean;
  proxy_masked: string;
  status_code: number | null;
  latency_ms: number | null;
  exit_ip: string | null;
  detail: string;
}

export interface ProxyTestResponse {
  ok: boolean;
  proxy_only: boolean;
  exit_ip: string | null;
  results: ProxyProbeResult[];
}

export interface Status {
  version: string;
  mock_mode: boolean;
  gateway: GatewayStatus;
  channels: ChannelStatus[];
  media: {
    stt_configured: boolean;
    stt_model: string;
    tts_provider?: TtsProvider;
    tts_configured?: boolean;
    tts_model?: string;
    tts_voice: string;
    tts_default_mode: "auto" | "on" | "off";
    ffmpeg_available: boolean;
  };
  push_targets: ImChannel[];
  proxy_configured: boolean;
  proxy?: ProxyStatusSummary;
  pending_approvals_count: number | null;
  yolo_mode?: boolean;
  approval_read_failures?: number;
  active_bindings_count: number;
}

export interface MuseSession {
  session_id: SessionId;
  title: string;
  is_main: boolean;
  updated_at_ms: number;
  pinned: boolean;
  archived: boolean;
}

export interface Attachment {
  kind: "image" | "file" | "voice" | "audio" | "video";
  filename: string;
  mime_type: string;
  url?: string | null;
  size_bytes?: number | null;
}

export interface MuseOverviewInfo {
  vm_id: string;
  identity: string;
  session_count: number;
  unread_count: number;
  pending_approvals_count: number;
  active_voice: string;
}

export interface MuseTaskInfo {
  task_id: string;
  title: string;
  schedule: string;
  enabled: boolean;
  paused: boolean;
  next_run_at: string;
  last_status: string;
}

export interface MuseGoalInfo {
  goal_id: string;
  title: string;
  status: string;
  summary: string;
}

export interface MuseMailThreadInfo {
  thread_id: string;
  subject: string;
  sender: string;
  snippet: string;
  updated_at: string;
  unread: boolean;
}

export interface MuseMailInfo {
  available: boolean;
  address: string;
  note: string;
  threads: MuseMailThreadInfo[];
}

export interface MuseConnectorInfo {
  connector_id: string;
  name: string;
  state: string;
  description: string;
}

export interface MuseActivityInfo {
  activity_id: string;
  title: string;
  status: string;
  detail: string;
  created_at: string;
}

export interface MuseSearchHit {
  session_id: SessionId;
  session_title: string;
  seq: number;
  role: string;
  snippet: string;
  created_at: string;
}

export interface MuseFileInfo {
  filename: string;
  kind: Attachment["kind"];
  mime_type: string;
  source_ref: string;
  seq: number;
  url: string | null;
}

export interface SessionBinding {
  conversation_key: string;
  channel: ChannelType;
  chat_id: string;
  scope: "private" | "group";
  muse_session_id: SessionId;
  muse_session_title: string;
  voice_mode: Status["media"]["tts_default_mode"];
  updated_at: string;
}

export interface InfoOverview {
  version: string;
  mock_mode: boolean;
  started_at: string;
  uptime_sec: number;
  gateway: GatewayStatus;
  muse: MuseOverviewInfo;
  channels: ChannelStatus[];
  proxy: ProxyStatusSummary;
  media: Status["media"];
  active_bindings_count: number;
  bindings: SessionBinding[];
}

export interface MuseChoiceGroup {
  widget_id: string;
  options: string[];
  selected: string | null;
}

export interface MuseMessage {
  seq: number;
  message_id: string;
  session_id: SessionId;
  role: "user" | "assistant" | "system";
  text: string;
  attachments: Attachment[];
  choices?: MuseChoiceGroup[];
  is_commentary: boolean;
  created_at: string;
}

export interface MuseReply {
  session_id: SessionId;
  text: string;
  messages: MuseMessage[];
  attachments: Attachment[];
  choices?: MuseChoiceGroup[];
  commentaries: string[];
  last_seq: number;
  timed_out: boolean;
  interjected?: boolean;
}

export type ChatSendResponse = { reply: MuseReply; interjected?: boolean };

export interface ApprovalChoice {
  id: string;
  label: string;
  style: "primary" | "danger" | "default";
}

export interface ApprovalRequest {
  approval_id: string;
  title: string;
  description: string;
  category: string;
  status: "pending" | "approved" | "denied" | "expired";
  choices: ApprovalChoice[];
  session_id: SessionId;
  created_at: string;
  decided_at: string | null;
}

export interface ActivityEvent {
  id: number | null;
  level: "info" | "warn" | "error" | "success";
  kind: string;
  title: string;
  detail: string;
  channel: string | null;
  session_id: SessionId;
  created_at: string;
  metadata?: {
    code?: string;
    failure?: "timeout" | "connection" | "proxy";
    duration_ms?: number;
    status_code?: number;
    failures?: number;
    retry_sec?: number;
    timeout_sec?: number;
    yolo?: boolean;
    yolo_mode?: boolean;
    sent_count?: number;
    failed_count?: number;
    targets?: { channel: string; ok: boolean }[];
  };
}
