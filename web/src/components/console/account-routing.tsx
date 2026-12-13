import { useEffect, useState } from "react";
import { LoaderCircle, Route, SlidersHorizontal, X } from "lucide-react";
import { Dialog } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import { imChannels, imPlatforms } from "@/lib/channels";
import type { AccountRouting, MuseAccount } from "@/lib/contracts";
import type { Resource } from "@/hooks/use-resource";
import { accountName, type Accounts } from "./accounts";
import { Trouble, type Notify } from "./primitives";
import { ConsoleSelect } from "./select";

const follow = "follow";

function choices(rows: MuseAccount[]) {
  const names = rows.map(accountName);
  return rows.map((row, i) => {
    const name = names[i];
    const unique = names.indexOf(name) === names.lastIndexOf(name);
    return [row.id, unique ? name : `${name}（${row.vm_id || row.id}）`] as const;
  });
}

function RoutingDialog({ initial, api, rows, close, saved, reload }: {
  initial: AccountRouting; api: ConsoleApi; rows: MuseAccount[];
  close: () => void; saved: (value: AccountRouting) => void; reload: () => void;
}) {
  const [service, setService] = useState(initial.service);
  const [channels, setChannels] = useState(initial.channels);
  const [keys, setKeys] = useState(initial.keys);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const names = choices(rows);
  function options(selected: string | null | undefined, canFollow = true) {
    const available = names.filter(([id], i) => id === selected || (rows[i].cookie_present && !rows[i].expired));
    return canFollow ? [[follow, "跟随服务账号"] as const, ...available] : available;
  }
  const changed = service !== initial.service
    || imChannels.some((ch) => channels[ch] !== initial.channels[ch])
    || keys.some((key, i) => key.account !== initial.keys[i].account);

  async function save() {
    if (!changed || saving) return;
    setSaving(true);
    setError("");
    try {
      const result = await api.updateRouting({
        revision: initial.revision, service,
        channels: Object.fromEntries(imChannels.map((ch) => [ch, channels[ch] ?? null])),
        keys: Object.fromEntries(keys.map((key) => [key.id, key.account])),
      });
      saved(result);
    } catch (failure) {
      setError(errorText(failure, "账号分配失败，请重试。"));
      setConflict(failure instanceof ApiError && failure.status === 409);
      setSaving(false);
    }
  }

  return <Dialog.Root open onOpenChange={(open) => { if (!open && !saving) close(); }}>
    <Dialog.Portal>
      <Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog routing-dialog" aria-describedby={undefined}>
        <header>
          <Dialog.Title>账号分配</Dialog.Title>
          <Dialog.Close asChild><Button variant="ghost" size="icon" aria-label="关闭" disabled={saving}><X size={17} /></Button></Dialog.Close>
        </header>
        <div className="routing-fields">
          <ConsoleSelect label="服务账号" value={service} options={options(service, false)} onChange={setService} disabled={saving} />
          <section>
            <h3>IM 渠道</h3>
            <div className="routing-grid">
              {imChannels.map((ch) => <ConsoleSelect key={ch} label={imPlatforms[ch].label}
                options={options(channels[ch])} value={channels[ch] ?? follow} disabled={saving}
                onChange={(value) => setChannels({ ...channels, [ch]: value === follow ? undefined : value })} />)}
            </div>
          </section>
          {!!keys.length && <section>
            <h3>API 密钥</h3>
            <div className="routing-grid">
              {keys.map((key) => <ConsoleSelect key={key.id} label={`API Key ${key.position}`}
                options={options(key.account)} value={key.account ?? follow} disabled={saving}
                onChange={(value) => setKeys(keys.map((k) => k.id === key.id
                  ? { ...k, account: value === follow ? null : value } : k))} />)}
            </div>
          </section>}
        </div>
        {error && <div className="field-error" role="alert">{error}</div>}
        <div className="proxy-dialog-actions">
          <Dialog.Close asChild><Button variant="outline" disabled={saving}>取消</Button></Dialog.Close>
          {conflict ? <Button onClick={reload}>重新加载</Button> :
            <Button onClick={() => void save()} disabled={!changed || saving}>
              {saving && <LoaderCircle size={15} className="motion-safe:animate-spin" />}{saving ? "验证账号中…" : "保存分配"}
            </Button>}
        </div>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

export function RoutingPanel({ api, accounts, routes, notify }: {
  api: ConsoleApi; accounts: Accounts; routes: Resource<AccountRouting>; notify: Notify;
}) {
  const [editing, setEditing] = useState(false);
  const current = routes.data;
  const refresh = routes.refresh;
  const service = accounts.data?.find((row) => row.is_service)?.id;
  useEffect(() => {
    // Keep an open draft on its original revision; stale saves offer a reload.
    if (!editing && service && current && current.service !== service) void refresh();
  }, [editing, service, current?.service, refresh]);
  if (routes.error) return <Trouble retry={() => void routes.refresh()}>读取账号分配失败。</Trouble>;
  if (!current || !accounts.data) return null;
  const names = new Map(choices(accounts.data));
  const overrides = [
    ...imChannels.filter((ch) => current.channels[ch]).map((ch) =>
      `${imPlatforms[ch].tag} → ${names.get(current.channels[ch]!) ?? "已移除"}`),
    ...current.keys.filter((k) => k.account).map((k) =>
      `API Key ${k.position} → ${names.get(k.account!) ?? "已移除"}`),
  ];
  return <section className="panel routing-summary">
    <Route size={19} aria-hidden="true" />
    <div>
      <h2>服务账号 <strong>{names.get(current.service) ?? "已移除"}</strong></h2>
      {!!overrides.length && <div>{overrides.map((text) => <span key={text}>{text}</span>)}</div>}
    </div>
    <Button variant="outline" size="sm" onClick={() => { setEditing(true); void routes.refresh(); }} disabled={routes.loading}>
      <SlidersHorizontal size={15} />账号分配
    </Button>
    {editing && !routes.loading && <RoutingDialog key={current.revision} initial={current}
      api={api} rows={accounts.data} close={() => setEditing(false)}
      reload={() => { void routes.refresh(); void accounts.refresh(); }}
      saved={(result) => {
        routes.update(() => result);
        accounts.update((old) => old?.map((row) => ({ ...row, is_service: row.id === result.service })));
        setEditing(false);
        notify({ title: "账号分配已生效", status: "success" });
      }} />}
  </section>;
}
