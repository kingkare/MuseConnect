import { useState, type ClipboardEvent, type FormEvent } from "react";
import {
  ArrowUpRight, Braces, ChevronRight, Chrome, Ellipsis, KeyRound, LoaderCircle,
  Pencil, Plus, RefreshCw, ShieldCheck, Trash2, UserRound, X,
} from "lucide-react";
import { Dialog, DropdownMenu } from "radix-ui";
import { BouncyAccordion } from "@/components/motion/bouncy-accordion";
import { Button } from "@/components/motion/button/base";
import { accountName, quotaStale, remaining, type Accounts } from "@/components/console/accounts";
import { Badge, Busy, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { errorText, SERVICE_ACCOUNT, type ConsoleApi } from "@/lib/api";
import type { MuseAccount } from "@/lib/contracts";
import { stampLabel } from "@/lib/presentation";

function Steps({ firefox }: { firefox?: boolean }) {
  return (
    <ol className="cookie-steps">
      <li>登录 <a href="https://muse.ai" target="_blank" rel="noreferrer">muse.ai <ArrowUpRight size={13} /></a>，按 <kbd>F12</kbd> 打开开发者工具。</li>
      <li>{firefox ? <>进入「存储」→「Cookie」，选择 <code>https://muse.ai</code>。</>
        : <>进入「应用」→「存储」→「Cookie」，选择 <code>https://muse.ai</code>。</>}</li>
      <li>找到 <code>hatch_sess</code>，复制「值」列并粘贴到凭证输入框。</li>
    </ol>
  );
}

type Action = "add" | "login" | "rename" | "remove";
type Editor = { action: Action; account?: MuseAccount };
const titles = { add: "添加 Muse 账号", login: "更新登录", rename: "修改账号备注", remove: "移除账号？" };
const compactTime = new Intl.DateTimeFormat("zh-CN", {
  month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function Quota({ item }: { item: MuseAccount }) {
  const quota = item.quota;
  if (!quota) return <div className="account-quota">
    <span>本周剩余</span>
    <strong className="quota-empty">{item.cookie_present ? "尚未同步" : "登录后查看"}</strong>
  </div>;
  const amount = quota.remaining_percent;
  return <div className="account-quota" data-low={amount < 20}>
    <div className="quota-heading">
      <span>{quotaStale(item) ? "上次剩余" : "本周剩余"}</span><strong>{remaining(item)}</strong>
    </div>
    <div className="quota-track" role="meter" aria-label="本周剩余额度" aria-valuenow={amount}
      aria-valuemin={0} aria-valuemax={100}><span style={{ width: `${amount}%` }} /></div>
    <div className="quota-details">
      <span>已用 {Number(quota.used_percent.toFixed(1))}%</span>
      {quota.resets_at && <span title={stampLabel(quota.resets_at)}>
        {compactTime.format(new Date(quota.resets_at))} 重置
      </span>}
    </div>
  </div>;
}

function AccountDialog({ editor, close, save }: {
  editor: Editor; close: () => void; save: (label: string, cookie: string) => Promise<void>;
}) {
  const { account, action } = editor;
  const [label, setLabel] = useState(account?.label ?? "");
  const [cookie, setCookie] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const login = action === "login" || action === "add";
  const maskTextarea = CSS.supports("-webkit-text-security", "disc");

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (saving || (login && !cookie.trim())) return;
    setSaving(true);
    setError("");
    try {
      await save(label.trim(), cookie.trim());
      close();
    } catch (failure) {
      setError(errorText(failure, "操作失败，请稍后重试。"));
      setSaving(false);
    }
  }

  function capturePasswordPaste(event: ClipboardEvent<HTMLInputElement>) {
    const pasted = event.clipboardData.getData("text");
    if (!/[\r\n]/.test(pasted)) return;
    // Native password fields strip line breaks; keep the pasted Netscape or
    // formatted JSON value in form state on browsers without textarea masking.
    event.preventDefault();
    setCookie(pasted);
    setError("");
  }

  const field = {
    id: "cookie-input",
    value: cookie,
    readOnly: saving,
    autoComplete: "off",
    autoCapitalize: "off",
    spellCheck: false,
    "aria-invalid": !!error,
    "aria-describedby": error ? "cookie-error" : undefined,
    placeholder: "粘贴 hatch_sess 或 Cookie 内容",
  };

  return <Dialog.Root open onOpenChange={(open) => { if (!open && !saving) close(); }}>
    <Dialog.Portal>
      <Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog account-dialog" aria-describedby={account ? "profile-desc" : undefined}>
        <form className="account-form" onSubmit={submit}>
          <header><Dialog.Title>{action === "login" && !account?.cookie_present ? "登录 Muse" : titles[action]}</Dialog.Title>
            <Dialog.Close asChild><Button variant="ghost" size="icon" aria-label="关闭" disabled={saving}><X size={17} /></Button></Dialog.Close>
          </header>
          {account && <Dialog.Description id="profile-desc">
            {action === "remove" ? `从本机移除「${accountName(account)}」的登录凭证，Muse 云端对话会保留。` : account.identity || accountName(account)}
          </Dialog.Description>}
          {(action === "add" || action === "rename") && <label className="profile-label">
            账号备注
            <input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={40} readOnly={saving}
              placeholder="可选，例如工作、个人" autoComplete="off" />
          </label>}
          {login && <>
            <label className="profile-label" htmlFor="cookie-input">Muse Cookie
              {maskTextarea
                ? <textarea {...field} className="cookie-input" rows={4}
                    onChange={(event) => { setCookie(event.target.value); setError(""); }} />
                : <input {...field} className="cookie-input" type="password" onPaste={capturePasswordPaste}
                    onChange={(event) => { setCookie(event.target.value); setError(""); }} />}
            </label>
            <BouncyAccordion classNames={{ item: "cookie-guide-item", trigger: "cookie-guide-trigger" }} items={[
              { id: "chromium", title: "从 Chrome / Edge 复制 Cookie", icon: <Chrome size={17} />, description: <Steps /> },
              { id: "firefox", title: "从 Firefox 复制 Cookie", icon: <Braces size={17} />, description: <Steps firefox /> },
            ]} />
          </>}
          {error && <p id="cookie-error" className="field-error" role="alert">{error}</p>}
          <div className="proxy-dialog-actions">
            <Dialog.Close asChild><Button variant="outline" disabled={saving}>取消</Button></Dialog.Close>
            <Button type="submit" className={action === "remove" ? "remove-profile" : ""}
              disabled={saving || (login && !cookie.trim()) || (action === "rename" && label.trim() === account?.label)}>
              {saving && <LoaderCircle size={16} className="motion-safe:animate-spin" />}
              {login ? saving ? "正在验证…" : "验证并保存" : action === "rename" ? "保存备注" : "确认移除"}
            </Button>
          </div>
        </form>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

export function CookiePage({ api, notify, accounts, mock, onUpdated, onRemoved }: {
  api: ConsoleApi; notify: Notify; accounts: Accounts; mock: boolean;
  onUpdated: () => void; onRemoved: (id: string) => void;
}) {
  const [editor, setEditor] = useState<Editor>();
  const [verifying, setVerifying] = useState("");
  const [refreshAll, setRefreshAll] = useState(false);
  const rows = [...(accounts.data ?? [])].sort((a, b) =>
    Number(b.id === api.accountId) - Number(a.id === api.accountId));
  const busy = !!accounts.switching || !!verifying || refreshAll;

  async function save(label: string, cookie: string) {
    if (!editor) return;
    const { action, account } = editor;
    if (action === "login" && account?.id === SERVICE_ACCOUNT) {
      await api.updateCookie(cookie, account.vm_id);
      await accounts.refresh();
      onUpdated();
      notify({ title: "服务账号已更新", status: "success" });
      void accounts.quota(SERVICE_ACCOUNT, true);
      return;
    }
    const result = account && action !== "add"
      ? await api.accountAction(account.id, action, action === "login" ? { cookie } : action === "rename" ? { label } : {})
      : await api.addAccount(label, cookie);
    accounts.update(() => result.accounts);
    if (action === "remove") onRemoved(result.id);
    if (action === "login" && account?.id === api.accountId) onUpdated();
    if (action === "login" || action === "add") void accounts.quota(result.id, true);
    const messages = { add: "已添加账号", login: "已更新登录", rename: "备注已保存", remove: "账号已移除" };
    notify({ title: messages[action], status: "success" });
  }

  async function verify(id: string) {
    setVerifying(id);
    try {
      const result = await api.accountAction(id, "verify");
      accounts.update(() => result.accounts);
      notify({ title: "登录验证通过", status: "success" });
    } catch (failure) {
      notify({ title: errorText(failure, "账号验证失败。"), status: "error" });
      void accounts.refresh();
    } finally {
      setVerifying("");
      if (id === api.accountId) onUpdated();
    }
  }

  async function refresh() {
    setRefreshAll(true);
    try {
      for (const item of rows) if (item.cookie_present) await accounts.quota(item.id);
    } finally {
      setRefreshAll(false);
    }
  }

  return <div className="page cookie-page">
    <PageHeading title="账号管理">
      {mock && <Badge>Mock · 模拟数据</Badge>}
      {rows.length > 1 && <Button variant="outline" size="sm" className="action-button"
        disabled={busy || accounts.refreshing.size > 0} onClick={() => void refresh()}>
        <RefreshCw size={15} className={refreshAll ? "motion-safe:animate-spin" : ""} />刷新全部额度
      </Button>}
      <Button size="sm" className="action-button" onClick={() => setEditor({ action: "add" })} disabled={busy}>
        <Plus size={16} />添加账号
      </Button>
    </PageHeading>
    {!!accounts.error && <Trouble retry={() => void accounts.refresh()}>读取账号列表失败。</Trouble>}
    {!accounts.data && accounts.loading && <Busy>正在读取账号</Busy>}
    <div className="profile-list">
      {rows.map((item) => {
        const active = api.accountId === item.id;
        const primary = item.id === SERVICE_ACCOUNT;
        const name = accountName(item);
        const loading = accounts.refreshing.has(item.id);
        const online = item.authenticated;
        return <section key={item.id} className="panel profile-row" data-active={active} aria-label={name}>
          <div className="profile-main">
            <div className="profile-identity">
              <span className="icon-tile">{primary ? <ShieldCheck size={20} /> : <UserRound size={20} />}</span>
              <div><div className="profile-title"><h2>{name}</h2>
                {active && <Badge tone="success">当前</Badge>}
                {item.quota?.plan && !mock && <span className="profile-plan">{item.quota.plan}</span>}
              </div>
              <div className="profile-sub">
                {item.label && item.identity && <span>{item.identity}</span>}
                {primary && <span>{name !== "服务账号" && "服务账号 · "}IM / ACP / API</span>}
                <span data-verified={online} title={item.last_checked_at ? `上次检查：${stampLabel(item.last_checked_at)}` : undefined}>
                  {verifying === item.id ? "验证中…" : !item.cookie_present ? "未登录" : online === null ? "已保存" : online ? "已验证" : "待验证"}
                </span>
              </div></div>
            </div>
            <Quota item={item} />
            <div className="profile-actions">
              {!item.cookie_present || online === false
                ? <Button size="sm" disabled={busy} onClick={() => setEditor({ action: "login", account: item })}>
                    <KeyRound size={14} />{item.cookie_present ? "重新登录" : "登录 Muse"}
                  </Button>
                : !active && <Button size="sm" variant="outline" disabled={busy} onClick={() => void accounts.switchTo(item)}>
                    {accounts.switching === item.id ? "验证中…" : "切换"}<ChevronRight size={14} />
                  </Button>}
              {item.cookie_present && <Button size="icon" variant="ghost" className="refresh-quota" aria-label={`刷新 ${name} 的额度`} title="刷新额度"
                disabled={busy || loading} onClick={() => void accounts.quota(item.id)}>
                <RefreshCw size={16} className={loading ? "motion-safe:animate-spin" : ""} />
                {active && online !== false && <span>刷新额度</span>}
              </Button>}
              <DropdownMenu.Root>
                <DropdownMenu.Trigger asChild>
                  <Button variant="ghost" size="icon" title="账号操作" aria-label={`${name} 的账号操作`} disabled={busy}>
                    <Ellipsis size={18} />
                  </Button>
                </DropdownMenu.Trigger>
                <DropdownMenu.Portal>
                  <DropdownMenu.Content className="menu-surface account-menu profile-actions-menu" sideOffset={6} align="end" collisionPadding={10}>
                    <DropdownMenu.Item onSelect={() => setEditor({ action: "rename", account: item })}><Pencil size={15} />修改备注</DropdownMenu.Item>
                    {item.cookie_present && <DropdownMenu.Item onSelect={() => void verify(item.id)}><ShieldCheck size={15} />重新验证</DropdownMenu.Item>}
                    {item.cookie_present && <DropdownMenu.Item disabled={loading} onSelect={() => setEditor({ action: "login", account: item })}><KeyRound size={15} />更新登录</DropdownMenu.Item>}
                    {!primary && !active && <>
                      <DropdownMenu.Separator />
                      <DropdownMenu.Item className="remove-item" disabled={loading} onSelect={() => setEditor({ action: "remove", account: item })}>
                        <Trash2 size={15} />移除账号
                      </DropdownMenu.Item>
                    </>}
                  </DropdownMenu.Content>
                </DropdownMenu.Portal>
              </DropdownMenu.Root>
            </div>
          </div>
          {item.quota && <footer>
            {item.quota.topup_balance !== null && <span>额外词元 <strong>{item.quota.topup_balance.toLocaleString("zh-CN")}</strong>
              {item.quota.topup_total !== null && ` / ${item.quota.topup_total.toLocaleString("zh-CN")}`}</span>}
            <span>{loading ? "正在刷新…" : `更新于 ${stampLabel(item.quota.checked_at)}`}</span>
          </footer>}
          {item.quota_error && <p className="field-error" role="alert">{item.quota_error}</p>}
        </section>;
      })}
    </div>
    {editor && <AccountDialog editor={editor} close={() => setEditor(undefined)} save={save} />}
  </div>;
}
