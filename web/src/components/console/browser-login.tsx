import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, CircleCheck, LoaderCircle, LogIn, Monitor, RefreshCw, TriangleAlert } from "lucide-react";
import { Dialog } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { errorText, type AccountResponse, type ConsoleApi } from "@/lib/api";
import type { LoginOptions, LoginProgress } from "@/lib/contracts";
import { LoginScreen } from "./login-screen";

export function BrowserLogin({ api, target, options, label, saving, setSaving, onSaved, launch, renewing }: {
  api: ConsoleApi; target: string | null; options: LoginOptions; label: string;
  launch: boolean; renewing: boolean;
  saving: boolean; setSaving: (value: boolean) => void; onSaved: (result: AccountResponse) => void;
}) {
  const [state, setState] = useState<LoginProgress>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [seconds, setSeconds] = useState(0);
  const ticket = useRef("");
  const live = useRef(false);
  const phase = state?.phase;
  const pending = phase === "opening" || phase === "waiting" || phase === "checking";
  const ready = state?.phase === "ready";
  const mock = options.mode === "mock";
  const embedded = options.mode === "embedded";
  const legacy = options.mode === "docker";
  const unavailable = options.mode === "off";
  const autoLaunch = useRef(launch && !mock && !unavailable);

  function release() {
    const id = ticket.current;
    ticket.current = "";
    if (id) void api.cancelBrowserLogin(id).catch(() => {});
  }

  useEffect(() => {
    live.current = true;
    // Only a direct login or renewal click opens a window. Adding an account
    // lets the user set a label and choose the sign-in method first.
    const timer = window.setTimeout(() => {
      if (autoLaunch.current) void proceed();
    }, 0);
    window.addEventListener("pagehide", release);
    return () => {
      window.clearTimeout(timer);
      live.current = false;
      window.removeEventListener("pagehide", release);
      release();
    };
  }, [api]);

  useEffect(() => {
    if (!state || busy || saving || !pending) return;
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      try {
        const next = await api.loginProgress(ticket.current);
        if (!cancelled) setState(next);
      } catch (failure) {
        if (!cancelled) fail(failure);
      }
    }, phase === "waiting" ? 950 : 450);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [api, state, busy, saving]);

  useEffect(() => {
    if (!state || saving || !(pending || ready)) return;
    const until = Date.now() + state.remaining * 1000;
    const tick = () => {
      const left = Math.max(0, Math.ceil((until - Date.now()) / 1000));
      setSeconds(left);
      if (!left) {
        release();
        setState(undefined);
        setError("登录已超时，请重新开始。");
      }
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, [state, saving]);

  function fail(failure: unknown) {
    release();
    setState(undefined);
    setError(errorText(failure, "登录中断，请重试。"));
  }

  async function proceed() {
    if (busy || saving) return;
    autoLaunch.current = false;
    setBusy(true);
    setError("");
    try {
      if (ready) {
        setSaving(true);
        const result = await api.confirmBrowserLogin(ticket.current, label.trim());
        ticket.current = "";
        if (live.current) onSaved(result);
      } else if (mock && phase === "waiting") {
        const result = await api.verifyBrowserLogin(ticket.current);
        if (live.current && ticket.current) setState(result);
      } else {
        const result = await api.startBrowserLogin(target);
        ticket.current = result.ticket;
        if (!live.current) { release(); return; }
        setState(result);
      }
    } catch (failure) {
      if (live.current) fail(failure);
    } finally {
      if (live.current) { setSaving(false); setBusy(false); }
    }
  }

  const failure = error || state?.error || options.error;
  const title = ready ? state.identity || state.vm_id
    : phase === "opening" ? "正在打开登录窗口"
    : phase === "waiting" ? (mock ? "等待模拟登录" : embedded ? "下方是服务器上的临时浏览器" : "等待 Muse 登录")
    : phase === "checking" ? "正在核对登录身份"
    : unavailable ? "暂时无法网页登录"
    : failure ? "登录未完成"
    : mock ? "模拟浏览器登录" : embedded ? "在本页打开 muse.ai" : legacy ? "独立登录桌面" : "在新窗口打开 muse.ai";
  const detail = failure || (ready ? (renewing ? "确认后更新此账号的登录。" : "请核对要绑定的账号。")
    : phase === "waiting" ? (mock || embedded ? "" : "在新窗口完成登录后，这里会自动显示账号。")
    : pending ? "" : mock ? "使用模拟账号体验绑定流程。"
    : embedded ? "登录使用此服务器上的独立浏览器。确认后保存账号。"
    : legacy ? "在独立登录桌面完成登录后，自动识别账号。"
    : "登录后自动识别账号，确认后保存。");
  const working = busy || phase === "checking" || phase === "opening";
  const Icon = working ? LoaderCircle : ready ? CircleCheck : failure ? TriangleAlert : Monitor;
  const action = saving ? "正在保存…" : ready ? renewing ? "确认更新" : "确认绑定"
    : phase === "waiting" ? "模拟登录"
    : phase === "checking" ? "验证中…" : phase === "opening" || busy ? "启动中…"
    : failure ? "重新登录" : mock ? "开始模拟" : "登录 Muse";
  return <>
    <div className="browser-login" data-error={!!failure} role="status">
      <span className="icon-tile"><Icon size={20} className={working ? "motion-safe:animate-spin" : ""} /></span>
      <div>
        <strong>{title}</strong>
        {ready && state.identity && state.vm_id && <small title={state.vm_id}>ID：{state.vm_id.length > 16 ? "…" + state.vm_id.slice(-8) : state.vm_id}</small>}
        {detail && <p>{detail}</p>}
        {legacy && phase === "waiting" && <a href="http://127.0.0.1:7900/?autoconnect=1&resize=scale" target="_blank" rel="noreferrer">
          打开登录桌面 <ArrowUpRight size={15} />
        </a>}
      </div>
      {(pending || ready) && seconds > 0 && <time aria-label="剩余时间">{Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, "0")}</time>}
    </div>
    {embedded && phase === "waiting" && <LoginScreen api={api} ticket={ticket.current} />}
    <div className="proxy-dialog-actions">
      <Dialog.Close asChild><Button variant="outline" disabled={saving}>取消</Button></Dialog.Close>
      {!unavailable && (phase !== "waiting" || mock) && <Button className="login-next" onClick={() => void proceed()} disabled={working || saving}>
        {working ? <LoaderCircle size={16} className="motion-safe:animate-spin" /> :
          ready || pending ? <CircleCheck size={16} /> : failure ? <RefreshCw size={16} /> : <LogIn size={16} />}
        {action}
      </Button>}
    </div>
  </>;
}
