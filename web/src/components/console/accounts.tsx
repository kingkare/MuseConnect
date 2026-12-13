import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ChevronDown, CircleAlert, LoaderCircle, UserRound, UsersRound } from "lucide-react";
import { DropdownMenu } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { useResource } from "@/hooks/use-resource";
import { errorText, PRIMARY_ACCOUNT, type ConsoleApi } from "@/lib/api";
import type { MuseAccount } from "@/lib/contracts";
import type { Notify } from "./primitives";

export function accountName(account: MuseAccount) {
  return account.label || account.identity || (account.id === PRIMARY_ACCOUNT ? "初始账号" : account.vm_id);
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
  api: ConsoleApi, notify: Notify, select: (id: string) => void, canLeave: () => boolean, page: string,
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
      if (item) update((old) => old?.map((row) => row.id === id ? {
        ...row, quota: item.quota, quota_history: item.quota_history, quota_error: item.quota_error,
        expired: item.expired, authenticated: item.authenticated, connected: item.connected,
      } : row));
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
    const check = () => {
      if (!document.hidden) void refresh();
    };
    const timer = window.setInterval(check, 30_000);
    document.addEventListener("visibilitychange", check);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", check);
    };
  }, [refresh]);

  useEffect(() => {
    if (document.hidden || refreshing.size || (page !== "cookie" && page !== "overview")) return;
    // Refresh one account at a time. Only the account list previews dormant profiles.
    const next = resource.data?.find((row) => {
      if (page !== "cookie" && row.id !== api.accountId) return false;
      if (!row.cookie_present || row.expired) return false;
      const checked = row.quota ? Date.parse(row.quota.checked_at) : 0;
      return Date.now() - Math.max(checked, attempted.current.get(row.id) ?? 0) >= REFRESH_INTERVAL;
    });
    if (next) void quota(next.id, true);
  }, [api.accountId, resource.data, refreshing, page, quota]);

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

export function AccountMenu({ accounts, manage }: { accounts: Accounts; manage: (loginId?: string) => void }) {
  const { current, data, switching } = accounts;
  const name = current ? accountName(current) : "选择账号";
  return <DropdownMenu.Root onOpenChange={(open) => { if (open) void accounts.refresh(); }}>
    <DropdownMenu.Trigger asChild>
      <Button variant="outline" size="sm" className="account-trigger" aria-label={`切换 Muse 账号，当前：${name}`} disabled={!!switching}>
        {switching ? <LoaderCircle size={16} className="motion-safe:animate-spin" />
          : data?.some((item) => item.expired) ? <CircleAlert size={16} className="account-expired" aria-label="有账号登录失效" /> : <UserRound size={16} />}
        <span>{name}</span>
        {current && !quotaStale(current) && <b title="本周剩余额度">{remaining(current)}</b>}
        <ChevronDown size={14} />
      </Button>
    </DropdownMenu.Trigger>
    <DropdownMenu.Portal>
      <DropdownMenu.Content className="menu-surface account-menu" align="end" sideOffset={8} collisionPadding={10}>
        <DropdownMenu.Label>切换 Muse 账号</DropdownMenu.Label>
        {data?.map((item) => <DropdownMenu.Item key={item.id} onSelect={() => item.cookie_present && !item.expired ? void accounts.switchTo(item) : manage(item.id)}
          data-selected={current?.id === item.id}>
          <span className="account-mark">{current?.id === item.id && <Check size={15} />}</span>
          <span className="account-name">{accountName(item)}</span>
          <span className="account-hint">{!item.cookie_present ? "去登录" : item.expired ? "重新登录" : item.authenticated === false ? "待验证"
            : item.quota ? `${quotaStale(item) ? "上次" : "余"} ${remaining(item)}` : item.is_service ? "服务" : ""}</span>
        </DropdownMenu.Item>)}
        <DropdownMenu.Separator />
        <DropdownMenu.Item onSelect={() => manage()}><UsersRound size={16} />管理账号</DropdownMenu.Item>
      </DropdownMenu.Content>
    </DropdownMenu.Portal>
  </DropdownMenu.Root>;
}
