import { useEffect, useRef, useState } from "react";
import { errorText, LOG_LIMIT, type ConsoleApi } from "@/lib/api";
import type { ActivityEvent, SessionId } from "@/lib/contracts";

export type StreamState = "connecting" | "live" | "reconnecting";
export const sessionKey = (id: SessionId) => id === null ? "main" : `side:${id}`;

export function activityKey(event: ActivityEvent) {
  return event.id === null
    ? JSON.stringify([event.created_at, event.kind, event.level, event.title, event.detail, event.channel, event.session_id])
    : `${event.id}:${event.created_at}`;
}

function mergeEvents(history: ActivityEvent[], live: ActivityEvent[]) {
  const unique = new Map<string, ActivityEvent>();
  for (const event of [...history, ...live]) unique.set(activityKey(event), event);
  return [...unique.values()].sort((a, b) =>
    Date.parse(b.created_at) - Date.parse(a.created_at) || (b.id ?? 0) - (a.id ?? 0),
  ).slice(0, LOG_LIMIT);
}

export function useLiveActivity(
  api: ConsoleApi,
  onActivity: (event: ActivityEvent) => void,
  onReconnect: () => void,
  expanded: boolean,
) {
  const [events, setEvents] = useState<ActivityEvent[]>([]);
  const [state, setState] = useState<StreamState>("connecting");
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyError, setHistoryError] = useState("");
  const [reconnects, setReconnects] = useState(0);
  const [sessionRevision, setSessionRevision] = useState(0);
  const [chatCursors, setChatCursors] = useState<Record<string, string>>({});
  const reloadHistory = useRef<() => void>(() => {});
  const limit = useRef(expanded ? LOG_LIMIT : 100);

  useEffect(() => {
    if (expanded && limit.current !== LOG_LIMIT) {
      limit.current = LOG_LIMIT;
      reloadHistory.current();
    }
  }, [expanded]);

  useEffect(() => {
    let source: EventSource;
    let timer: number | undefined;
    let controller: AbortController | undefined;
    let hasOpened = false;
    let historyRequested = false;
    let buffered: ActivityEvent[] | null = null;
    let delay = 2000;
    let disposed = false;

    const loadHistory = () => {
      historyRequested = true;
      controller?.abort();
      const current = new AbortController();
      controller = current;
      const receivedDuringRead: ActivityEvent[] = [];
      buffered = receivedDuringRead;
      setHistoryLoading(true);
      setHistoryError("");
      void api.activities(current.signal, limit.current).then(
        (history) => {
          // The server's snapshot replaces the old window. Only events that
          // raced this read need merging, including after a Mock restart.
          if (!current.signal.aborted) setEvents(mergeEvents(history, receivedDuringRead));
        },
        (error: unknown) => {
          if (!current.signal.aborted) setHistoryError(errorText(error, "读取历史日志失败。"));
        },
      ).finally(() => {
        if (!current.signal.aborted) {
          buffered = null;
          setHistoryLoading(false);
        }
      });
    };
    reloadHistory.current = loadHistory;

    const connect = () => {
      if (disposed) return;
      source = new EventSource(api.eventsUrl());
      source.onopen = () => {
        setState("live");
        delay = 2000;
        loadHistory();
        if (hasOpened) {
          setReconnects((count) => count + 1);
          setSessionRevision((revision) => revision + 1);
          onReconnect();
        }
        hasOpened = true;
      };
      source.addEventListener("activity", (message: MessageEvent<string>) => {
        let event: ActivityEvent;
        try {
          event = JSON.parse(message.data) as ActivityEvent;
        } catch {
          return;
        }
        if (!event || typeof event.created_at !== "string" || typeof event.title !== "string") return;
        if (buffered) {
          buffered.push(event);
          if (buffered.length > LOG_LIMIT) buffered.shift();
        }
        setEvents((previous) => mergeEvents([event], previous));
        if (event.kind === "session") setSessionRevision((revision) => revision + 1);
        if (event.kind === "push" || event.kind === "message") {
          setChatCursors((previous) => ({ ...previous, [sessionKey(event.session_id)]: activityKey(event) }));
        }
        onActivity(event);
      });
      source.onerror = () => {
        setState("reconnecting");
        if (!historyRequested) loadHistory();
        // The browser retries recoverable network errors. HTTP errors can
        // close EventSource permanently, so only CLOSED needs a new instance.
        if (source.readyState === EventSource.CLOSED) {
          clearTimeout(timer);
          timer = window.setTimeout(connect, delay);
          delay = Math.min(delay * 2, 30_000);
        }
      };
    };

    connect();
    return () => {
      disposed = true;
      clearTimeout(timer);
      controller?.abort();
      source.close();
      reloadHistory.current = () => {};
    };
  }, [api, onActivity, onReconnect]);

  return { events, state, historyLoading, historyError, reconnects, sessionRevision, chatCursors, reloadHistory };
}
