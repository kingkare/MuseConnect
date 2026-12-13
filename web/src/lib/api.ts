import type {
  AboutInfo, AcpCleanupResponse, AcpStatusResponse, ActivityEvent, ApprovalRequest, ChatSendResponse, CompatCleanupResponse, CompatStatus,
  AccountRouting, GatewayStatus, Health, InfoOverview, LoginOptions, LoginProgress, MuseAccount, MuseActivityInfo, RoutingChange,
  MuseConnectorInfo, MuseFileInfo, MuseGoalInfo, MuseMailInfo, MuseMessage,
  MuseSearchHit, MuseSession, MuseTaskInfo, ProactivePushConfig, ProxyConfigView, ProxyTestResponse, ProxyUpdateRequest,
  PushConfigResponse, PushPollNowResponse, PushSendRequest, PushSendResponse, SessionId, SettingsUpdateResponse,
  SettingsView, Status, TelegramSyncCommandsResponse, TTSTestResponse, UpdateCheckResult,
} from "./contracts";

export const TOKEN_KEY = "muse_connect_admin_token";
export const ACCOUNT_KEY = "muse_connect_profile";
export const LOG_LIMIT = 1000;
export const PRIMARY_ACCOUNT = "default";
export type AccountAction = "verify" | "quota" | "login" | "rename" | "remove" | "yolo";
export type AccountResponse = { id: string; accounts: MuseAccount[] };
export type ChatAction = "rename" | "pin" | "unpin" | "archive" | "unarchive";

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

export function errorText(error: unknown, fallback = "请求失败，请重试。") {
  return error instanceof ApiError ? error.message : fallback;
}

async function request<T>(url: string, token: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let response: Response;
  try {
    response = await fetch(url, { ...options, headers, cache: "no-store" });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError(0, "连接服务失败，请稍后重试。");
  }
  const payload: unknown = await response.json().catch(() => undefined);
  if (!response.ok) {
    const detail = payload && typeof payload === "object" && "detail" in payload ? payload.detail : null;
    throw new ApiError(
      response.status,
      typeof detail === "string" && detail ? detail : `请求失败（HTTP ${response.status}）。`,
    );
  }
  if (payload === undefined) throw new ApiError(response.status, "服务返回了无效的响应。");
  return payload as T;
}

function json(method: "POST" | "PUT", body: object, signal?: AbortSignal): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal };
}

export const health = (signal?: AbortSignal) => request<Health>("/healthz", "", { signal });
export const verify = (token: string, signal?: AbortSignal) =>
  request<{ ok: boolean; auth_required: boolean }>("/api/auth/verify", "", json("POST", { token }, signal));

function withToken(url: URL, token: string) {
  if (token) url.searchParams.set("token", token);
  return url.pathname + url.search;
}

export function createApi(token: string, accountId = PRIMARY_ACCOUNT) {
  function scoped<T>(path: string, options: RequestInit) {
    const headers = new Headers(options.headers);
    if (accountId !== PRIMARY_ACCOUNT) headers.set("X-Muse-Account", accountId);
    return request<T>(path, token, { ...options, headers });
  }
  const get = <T>(path: string, signal?: AbortSignal) => scoped<T>(path, { signal });
  const post = <T>(path: string, body: object) => scoped<T>(path, json("POST", body));
  const put = <T>(path: string, body: object) => scoped<T>(path, json("PUT", body));
  function browserLogin<T>(action: string, ticket: string, body: object = {}) {
    return scoped<T>(`/api/browser-login/${action}`, {
      ...json("POST", body), keepalive: action === "cancel",
      headers: { "Content-Type": "application/json", "X-Muse-Login": ticket },
    });
  }
  function streamUrl(url: URL) {
    if (accountId !== PRIMARY_ACCOUNT) url.searchParams.set("account", accountId);
    else url.searchParams.delete("account");
    return withToken(url, token);
  }
  function mediaUrl(path: string | null | undefined) {
    if (!path) return undefined;
    try {
      const url = new URL(path, location.origin);
      // Only forward the administrator token to the local media endpoint.
      if (url.origin !== location.origin || !url.pathname.startsWith("/api/media/")) return undefined;
      return streamUrl(url);
    } catch {
      return undefined;
    }
  }

  return {
    accountId,
    accounts: async (signal?: AbortSignal) => (await get<{ accounts: MuseAccount[] }>("/api/accounts", signal)).accounts,
    getRouting: (signal: AbortSignal) => get<AccountRouting>("/api/account-routing", signal),
    updateRouting: (body: RoutingChange) => put<AccountRouting>("/api/account-routing", body),
    loginOptions: (signal: AbortSignal) => get<LoginOptions>("/api/browser-login", signal),
    startBrowserLogin: (target: string | null) =>
      post<LoginProgress & { ticket: string }>("/api/browser-login/start", { target, automatic: true }),
    loginScreen: (ticket: string) => browserLogin<{ grant: string }>("screen", ticket),
    loginProgress: (ticket: string) => browserLogin<LoginProgress>("status", ticket),
    verifyBrowserLogin: (ticket: string) => browserLogin<LoginProgress>("verify", ticket),
    confirmBrowserLogin: (ticket: string, label: string) =>
      browserLogin<AccountResponse>("confirm", ticket, { label }),
    cancelBrowserLogin: (ticket: string) => browserLogin("cancel", ticket),
    addAccount: (label: string, cookie: string) => post<AccountResponse>("/api/accounts", { label, cookie }),
    accountAction: (id: string, action: AccountAction, body: object = {}) =>
      post<AccountResponse>(`/api/accounts/${encodeURIComponent(id)}/${action}`, body),
    status: (signal?: AbortSignal) => get<Status>("/api/status", signal),
    getSettings: (signal?: AbortSignal) => get<SettingsView>("/api/settings", signal),
    updateSettings: (patch: Record<string, unknown>) => put<SettingsUpdateResponse>("/api/settings", patch),
    resetSettings: (section?: string) => post<SettingsUpdateResponse>("/api/settings/reset", section === undefined ? {} : { section }),
    testTts: (body?: { text?: string; voice?: Record<string, unknown> }) => post<TTSTestResponse>("/api/settings/tts/test", body ?? {}),
    getAbout: (signal?: AbortSignal) => get<AboutInfo>("/api/system/about", signal),
    checkUpdate: (force = false, signal?: AbortSignal) => get<UpdateCheckResult>(
      `/api/system/update-check?force=${force ? "true" : "false"}`, signal),
    getAcpStatus: (signal?: AbortSignal) => get<AcpStatusResponse>("/api/acp/status", signal),
    deleteAcpSession: (sessionId: string) => request<{ ok: boolean; session_id: string }>(
      `/api/acp/sessions/${encodeURIComponent(sessionId)}`, token, { method: "DELETE" }),
    cleanupAcpThreads: (all?: boolean) => post<AcpCleanupResponse>("/api/acp/cleanup", { all: Boolean(all) }),
    compatStatus: (signal?: AbortSignal) => get<CompatStatus>("/api/compat/status", signal),
    deleteCompatSession: (key: string) => scoped<{ ok: boolean; removed: boolean; conversation_key: string }>(
      `/api/compat/sessions/${encodeURIComponent(key)}`, { method: "DELETE" }),
    cleanupCompat: (all: boolean) => post<CompatCleanupResponse>("/api/compat/cleanup", { all }),
    syncTelegramCommands: () => request<TelegramSyncCommandsResponse>(
      "/api/channels/telegram/sync-commands", token, { method: "POST" }),
    getPushConfig: (signal?: AbortSignal) => get<PushConfigResponse>("/api/push/config", signal),
    updatePushConfig: (patch: Partial<ProactivePushConfig>) => put<PushConfigResponse>("/api/push/config", patch),
    sendPushMessage: (body: PushSendRequest) => post<PushSendResponse>("/api/push/send", body),
    pollPushNow: () => request<PushPollNowResponse>("/api/push/poll-now", token, { method: "POST" }),
    updateCookie: (cookie: string, expected_vm: string) =>
      post<{ ok: boolean; gateway: GatewayStatus }>("/api/cookie", { cookie, expected_vm }),
    proxy: (signal?: AbortSignal) => get<ProxyConfigView>("/api/proxy", signal),
    updateProxy: (body: ProxyUpdateRequest) => put<{ ok: boolean; proxy: ProxyConfigView }>("/api/proxy", body),
    resetProxy: () => post<{ ok: boolean; proxy: ProxyConfigView }>("/api/proxy/reset", {}),
    testProxy: (candidate?: ProxyUpdateRequest) => post<ProxyTestResponse>("/api/proxy/test", candidate ?? {}),
    chats: async (signal?: AbortSignal) => (await get<{ sessions: MuseSession[] }>("/api/chats?include_archived=true", signal)).sessions,
    updateChat: async (session_id: string, action: ChatAction, title?: string) =>
      (await post<{ sessions: MuseSession[] }>("/api/chats/action", { session_id, action, title })).sessions,
    createChat: (title: string) => post<{ session: MuseSession }>("/api/chats", { title }),
    messages: async (session_id: SessionId, signal?: AbortSignal, { beforeSeq, limit = 50 }: {
      beforeSeq?: number; limit?: number;
    } = {}) => {
      const query = new URLSearchParams({ limit: String(limit) });
      if (session_id !== null) query.set("session_id", session_id);
      if (beforeSeq !== undefined) query.set("before_seq", String(beforeSeq));
      return (await get<{ session_id: SessionId; messages: MuseMessage[] }>(`/api/chats/messages?${query}`, signal)).messages;
    },
    send: (text: string, session_id: SessionId, files: File[]) => {
      if (!files.length) return post<ChatSendResponse>("/api/chat/send", { text, session_id });
      const body = new FormData();
      body.set("text", text);
      body.set("session_id", session_id ?? "");
      for (const file of files) body.append("files", file);
      return scoped<ChatSendResponse>("/api/chat/send", { method: "POST", body });
    },
    approvals: async (signal?: AbortSignal) => (await get<{ approvals: ApprovalRequest[] }>("/api/approvals", signal)).approvals,
    decide: (id: string, decision: string) =>
      post<{ approval: ApprovalRequest }>(`/api/approvals/${encodeURIComponent(id)}/decide`, { decision }),
    activities: async (signal?: AbortSignal, limit = 100) =>
      (await get<{ activities: ActivityEvent[] }>(`/api/activities?limit=${limit}`, signal)).activities,
    exportLogs: async (ids: number[], signal: AbortSignal) => {
      const report = await scoped<{ count: number; exported_at: string }>(
        "/api/activities/export", json("POST", { ids }, signal),
      );
      if (signal.aborted) return;
      const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = `MuseConnect-${new Date(report.exported_at).toISOString().slice(0, 19).replace(/[-:]/g, "")}Z.json`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    },
    infoOverview: (signal?: AbortSignal) => get<InfoOverview>("/api/info/overview", signal),
    infoTasks: (signal?: AbortSignal) =>
      get<{ tasks: MuseTaskInfo[] }>("/api/info/tasks", signal).then((r) => r.tasks),
    infoGoals: (signal?: AbortSignal) =>
      get<{ goals: MuseGoalInfo[] }>("/api/info/goals", signal).then((r) => r.goals),
    infoMail: (limit = 10, signal?: AbortSignal) => get<MuseMailInfo>(`/api/info/mail?limit=${limit}`, signal),
    infoConnectors: (connectedOnly = true, signal?: AbortSignal) =>
      get<{ connectors: MuseConnectorInfo[] }>(`/api/info/connectors?connected_only=${connectedOnly}`, signal)
        .then((r) => r.connectors),
    infoActivity: (limit = 15, signal?: AbortSignal) =>
      get<{ activities: MuseActivityInfo[] }>(`/api/info/activity?limit=${limit}`, signal).then((r) => r.activities),
    infoFiles: (sessionId: SessionId = null, limit = 20, signal?: AbortSignal) => {
      const query = new URLSearchParams({ limit: String(limit) });
      if (sessionId !== null) query.set("session_id", sessionId);
      return get<{ session_id: SessionId; files: MuseFileInfo[] }>(`/api/info/files?${query}`, signal);
    },
    uploadFiles: (files: File[]) => {
      const body = new FormData();
      for (const file of files) body.append("files", file);
      return scoped<{ files: MuseFileInfo[] }>("/api/info/files/upload", { method: "POST", body });
    },
    infoSearch: (q: string, sessionId: SessionId = null, limit = 15, signal?: AbortSignal) => {
      const query = new URLSearchParams({ q, limit: String(limit) });
      if (sessionId !== null) query.set("session_id", sessionId);
      return get<{ query: string; session_id: SessionId; hits: MuseSearchHit[] }>(`/api/info/search?${query}`, signal);
    },
    eventsUrl: () => streamUrl(new URL("/api/events", location.origin)),
    mediaUrl,
    downloadMedia: async (path: string, filename: string) => {
      const url = mediaUrl(path);
      if (!url) throw new ApiError(0, "附件地址无效。");
      const response = await fetch(url, {
        cache: "no-store",
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
      });
      if (!response.ok) throw new ApiError(response.status, `下载失败（HTTP ${response.status}）。`);
      const blobUrl = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = blobUrl;
      link.download = filename;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
    },
    mock: (kind: "proactive" | "approval") => post<{ ok: boolean }>("/api/mock/trigger", {
      kind,
      title: kind === "approval" ? "模拟审批请求" : "模拟主动推送",
      text: kind === "approval" ? "确认是否允许 Muse 执行这项测试操作。" : "这是一条来自 Muse 的模拟主动推送。",
    }),
  };
}

export type ConsoleApi = ReturnType<typeof createApi>;
