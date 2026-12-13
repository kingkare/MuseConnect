import type { GatewayStatus, MuseSession } from "./contracts";
export { channelLabel } from "./channels";

const clock = new Intl.DateTimeFormat("zh-CN", { hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const stamp = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const day = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" });

function displayDate(format: Intl.DateTimeFormat, value: string | number | Date) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : format.format(date);
}

export const timeLabel = (value: string | number | Date) => displayDate(clock, value);
export const stampLabel = (value: string | number | Date) => displayDate(stamp, value);
export const dayLabel = (value: string | number | Date) => displayDate(day, value);
export const versionLabel = (version: string) => `v${version.replace(/^v/i, "")}`;
export const sessionTitle = (session: MuseSession) => session.is_main ? "主对话" : session.title || "未命名对话";

export function cookieStatus(gateway: GatewayStatus | undefined) {
  if (!gateway) return { label: "待获取", tone: "neutral" } as const;
  if (!gateway.cookie_present) return { label: "未配置", tone: "warning" } as const;
  if (gateway.authenticated) return { label: "验证通过", tone: "success" } as const;
  if (/expired|过期|失效/i.test(gateway.last_error ?? "")) return { label: "已过期或失效", tone: "error" } as const;
  if (/401|unauthorized|invalid.{0,16}cookie|鉴权失败|认证失败/i.test(gateway.last_error ?? "")) {
    return { label: "验证失败", tone: "error" } as const;
  }
  return { label: "已配置，待验证", tone: "warning" } as const;
}

export function fileSize(bytes: number) {
  return bytes < 1024
    ? `${bytes} B`
    : bytes < 1024 * 1024
      ? `${(bytes / 1024).toFixed(1)} KB`
      : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
