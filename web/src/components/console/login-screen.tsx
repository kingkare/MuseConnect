import { useEffect, useRef, useState } from "react";
import { LoaderCircle, RefreshCw } from "lucide-react";
import type RFB from "@novnc/novnc";
import { Button } from "@/components/motion/button/base";
import type { ConsoleApi } from "@/lib/api";

export function LoginScreen({ api, ticket }: { api: ConsoleApi; ticket: string }) {
  const host = useRef<HTMLDivElement>(null);
  const [connection, setConnection] = useState<"opening" | "connected" | "lost">("opening");
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const target = host.current;
    if (!target) return;
    let active = true;
    let client: RFB | undefined;
    let socket: WebSocket | undefined;
    let timer: number;
    setConnection("opening");

    const lost = () => {
      if (!active) return;
      window.clearTimeout(timer);
      // A successful login closes the screen before the next status response.
      timer = window.setTimeout(() => { if (active) setConnection("lost"); }, 1300);
    };
    async function attach(view: HTMLDivElement) {
      const { default: Viewer } = await import("@novnc/novnc");
      if (!active) return;
      const { grant } = await api.loginScreen(ticket);
      if (!active) return;
      const address = new URL("/api/browser-login/screen", location.href);
      address.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      const channel = new WebSocket(address);
      socket = channel;
      channel.addEventListener("open", () => { if (active) channel.send(grant); }, { once: true });
      channel.addEventListener("close", lost, { once: true });
      client = new Viewer(view, channel);
      client.background = "var(--sage-3)";
      client.scaleViewport = true;
      client.showDotCursor = true;
      client.addEventListener("connect", () => {
        window.clearTimeout(timer);
        if (active) setConnection("connected");
      });
      client.addEventListener("credentialsrequired", () => client?.disconnect());
      timer = window.setTimeout(() => { client?.disconnect(); lost(); }, 15_000);
    }
    void attach(target).catch(lost);
    return () => {
      active = false;
      window.clearTimeout(timer);
      client?.disconnect();
      socket?.close();
      target.replaceChildren();
    };
  }, [api, ticket, retry]);

  return <div className="login-screen">
    <div className="login-screen-view" ref={host} role="group" aria-label="Muse 官网登录窗口" />
    {connection !== "connected" && <div className="login-screen-status" role="status">
      {connection === "lost" ? <>
        登录窗口已断开
        <Button size="sm" variant="outline" onClick={() => setRetry((value) => value + 1)}>
          <RefreshCw size={15} />重新连接
        </Button>
      </> : <><LoaderCircle size={17} className="motion-safe:animate-spin" />正在连接登录窗口</>}
    </div>}
  </div>;
}
