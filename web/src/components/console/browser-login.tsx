import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, CircleCheck, ExternalLink, LoaderCircle, Monitor, RefreshCw, TriangleAlert } from "lucide-react";
import { Dialog } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { errorText, type AccountResponse, type ConsoleApi } from "@/lib/api";
import type { LoginOptions, LoginProgress } from "@/lib/contracts";

export function BrowserLogin({ api, target, options, label, saving, setSaving, onSaved }: {
  api: ConsoleApi; target: string | null; options: LoginOptions; label: string;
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
  const desktop = options.mode === "docker";

  function release() {
    const id = ticket.current;
    ticket.current = "";
    if (id) void api.cancelBrowserLogin(id).catch(() => {});
  }

  useEffect(() => {
    live.current = true;
    window.addEventListener("pagehide", release);
    return () => {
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
    }, phase === "waiting" ? 1800 : 500);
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
    setBusy(true);
    setError("");
    try {
      if (ready) {
        setSaving(true);
        const result = await api.confirmBrowserLogin(ticket.current, label.trim());
        ticket.current = "";
        if (live.current) onSaved(result);
      } else if (phase === "waiting") {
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

  const failure = error || state?.error;
  const title = ready ? state.identity || state.vm_id
    : phase === "opening" ? "正在打开登录窗口"
    : phase === "waiting" ? (mock ? "等待模拟登录" : "等待 Muse 登录")
    : phase === "checking" ? "正在核对登录身份"
    : failure ? "登录未完成"
    : options.mode === "off" ? "当前可使用手动导入"
    : mock ? "模拟浏览器登录" : "在独立窗口登录 Muse";
  const detail = failure || options.error || (ready ? (target ? "请核对身份，确认后更新登录。" : "请确认这是你要绑定的账号。")
    : phase === "waiting" ? (mock ? "" : "在 Muse 官网完成登录，再回到这里核对账号。")
    : pending ? "" : mock ? "使用模拟账号体验绑定流程。"
    : desktop ? "在登录桌面访问 muse.ai，确认后将登录凭证保存到此服务。"
    : "在本机登录 muse.ai，确认后将登录凭证保存到此服务。");
  const working = busy || phase === "checking" || phase === "opening";
  const Icon = working ? LoaderCircle : ready ? CircleCheck : failure ? TriangleAlert : Monitor;
  const action = saving ? "正在保存…" : ready ? target ? "确认更新" : "确认绑定"
    : phase === "waiting" ? mock ? "模拟登录" : "我已登录，核对账号"
    : phase === "checking" ? "验证中…" : phase === "opening" || busy ? "启动中…"
    : failure ? "重新登录" : mock ? "开始模拟" : "打开登录窗口";
  return <>
    <div className="browser-login" data-error={!!failure} role="status">
      <span className="icon-tile"><Icon size={20} className={working ? "motion-safe:animate-spin" : ""} /></span>
      <div>
        <strong>{title}</strong>
        {ready && state.identity && state.vm_id && <small title={state.vm_id}>ID：{state.vm_id.length > 16 ? "…" + state.vm_id.slice(-8) : state.vm_id}</small>}
        {detail && <p>{detail}</p>}
        {desktop && phase === "waiting" && <a href="http://127.0.0.1:7900/?autoconnect=1&resize=scale" target="_blank" rel="noreferrer">
          打开登录桌面 <ArrowUpRight size={15} />
        </a>}
      </div>
      {(pending || ready) && seconds > 0 && <time aria-label="剩余时间">{Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, "0")}</time>}
    </div>
    <div className="proxy-dialog-actions">
      <Dialog.Close asChild><Button variant="outline" disabled={saving}>取消</Button></Dialog.Close>
      {options.mode !== "off" && <Button className="login-next" onClick={() => void proceed()} disabled={working || saving}>
        {working ? <LoaderCircle size={16} className="motion-safe:animate-spin" /> :
          ready || pending ? <CircleCheck size={16} /> : failure ? <RefreshCw size={16} /> : <ExternalLink size={16} />}
        {action}
      </Button>}
    </div>
  </>;
}
