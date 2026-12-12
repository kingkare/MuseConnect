import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ChevronDown, LoaderCircle, UserRound, UsersRound } from "lucide-react";
import { DropdownMenu } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { useResource } from "@/hooks/use-resource";
import { errorText, SERVICE_ACCOUNT, type ConsoleApi } from "@/lib/api";
import type { MuseAccount } from "@/lib/contracts";
import type { Notify } from "./primitives";

export function accountName(account: MuseAccount) {
  return account.label || account.identity || (account.id === SERVICE_ACCOUNT ? "服务账号" : account.vm_id);
}

const REFRESH_INTERVAL = 5 * 60_000;

export function quotaStale(account: MuseAccount) {
  const quota = account.quota;
  return !quota || !!account.quota_error || account.authenticated === false
    || Date.now() - Date.parse(quota.checked_at) > 3 * REFRESH_INTERVAL
    || (!!quota.resets_at && Date.parse(quota.resets_at) <= Date.now());
}

export function remaining(account: MuseAccount) {
  if (!account.quota) return "—";
  const value = account.quota.remaining_percent;
  return value > 0 && value < 0.1 ? "<0.1%" : `${Number(value.toFixed(1))}%`;
}

export function useAccounts(
  api: ConsoleApi, notify: Notify, select: (id: string) => void, canLeave: () => boolean, preview: boolean,
) {
  const resource = useResource(api.accounts);
  const { update, refresh } = resource;
  const [switching, setSwitching] = useState("");
  const [refreshing, setRefreshing] = useState(new Set<string>());
  const pending = useRef(new Set<string>());
  const current = resource.data?.find((item) => item.id === api.accountId);
  const attempted = useRef(new Map<string, number>());

  const quota = useCallback(async (id: string, quiet = false) => {
    if (pending.current.has(id)) return;
    pending.current.add(id);
    attempted.current.set(id, Date.now());
    setRefreshing(new Set(pending.current));
    try {
      const result = await api.accountAction(id, "quota");
      const item = result.accounts.find((row) => row.id === id);
      if (item) update((old) => old?.map((row) => row.id === id ? item : row));
    } catch (failure) {
      const message = errorText(failure, "读取额度失败。");
      update((old) => old?.map((row) => row.id === id ? { ...row, quota_error: message } : row));
      if (!quiet) notify({ title: message, status: "error" });
    } finally {
      pending.current.delete(id);
      setRefreshing(new Set(pending.current));
    }
  }, [api, notify, update]);

  useEffect(() => {
    if (!preview || !current?.cookie_present || current.authenticated === false) return;
    const check = () => {
      const checked = current.quota ? Date.parse(current.quota.checked_at) : 0;
      const last = Math.max(checked, attempted.current.get(current.id) ?? 0);
      if (!document.hidden && Date.now() - last >= REFRESH_INTERVAL) void quota(current.id, true);
    };
    check();
    const timer = window.setInterval(check, 60_000);
    return () => window.clearInterval(timer);
  }, [current, preview, quota]);

  async function switchTo(account: MuseAccount) {
    if (switching || account.id === api.accountId || !canLeave()) return;
    setSwitching(account.id);
    try {
      await api.accountAction(account.id, "verify");
      select(account.id);
    } catch (failure) {
      notify({ title: "切换账号失败", description: errorText(failure, "请重新验证登录。"), status: "error" });
      void refresh();
    } finally {
      setSwitching("");
    }
  }

  return { ...resource, current, quota, switching, refreshing, switchTo };
}

export type Accounts = ReturnType<typeof useAccounts>;

export function AccountMenu({ accounts, manage }: { accounts: Accounts; manage: () => void }) {
  const { current, data, switching } = accounts;
  const name = current ? accountName(current) : "选择账号";
  return <DropdownMenu.Root onOpenChange={(open) => { if (open) void accounts.refresh(); }}>
    <DropdownMenu.Trigger asChild>
      <Button variant="outline" size="sm" className="account-trigger" aria-label={`切换 Muse 账号，当前：${name}`} disabled={!!switching}>
        {switching ? <LoaderCircle size={16} className="motion-safe:animate-spin" /> : <UserRound size={16} />}
        <span>{name}</span>
        {current && !quotaStale(current) && <b title="本周剩余额度">{remaining(current)}</b>}
        <ChevronDown size={14} />
      </Button>
    </DropdownMenu.Trigger>
    <DropdownMenu.Portal>
      <DropdownMenu.Content className="menu-surface account-menu" align="end" sideOffset={8} collisionPadding={10}>
        <DropdownMenu.Label>切换 Muse 账号</DropdownMenu.Label>
        {data?.map((item) => <DropdownMenu.Item key={item.id} onSelect={() => item.cookie_present ? void accounts.switchTo(item) : manage()}
          data-selected={current?.id === item.id}>
          <span className="account-mark">{current?.id === item.id && <Check size={15} />}</span>
          <span className="account-name">{accountName(item)}</span>
          <span className="account-hint">{!item.cookie_present ? "去登录" : item.authenticated === false ? "待验证"
            : item.quota ? `${quotaStale(item) ? "上次" : "余"} ${remaining(item)}` : item.id === SERVICE_ACCOUNT ? "服务" : ""}</span>
        </DropdownMenu.Item>)}
        <DropdownMenu.Separator />
        <DropdownMenu.Item onSelect={manage}><UsersRound size={16} />管理账号</DropdownMenu.Item>
      </DropdownMenu.Content>
    </DropdownMenu.Portal>
  </DropdownMenu.Root>;
}
