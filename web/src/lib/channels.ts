import { Bot, Gamepad2, MessagesSquare, Plane, Send, Workflow, type LucideIcon } from "lucide-react";
import type { ChannelStatus, ImChannel } from "./contracts";

export const imPlatforms = {
  qq: { label: "QQ OneBot v11", tag: "OneBot", protocol: "NapCat / Lagrange", icon: MessagesSquare },
  qq_bot: { label: "官方 QQ Bot", tag: "QQ Bot", protocol: "OpenAPI v2（WS / Webhook）", icon: Bot },
  telegram: { label: "Telegram", tag: "Telegram", protocol: "Bot API 长轮询", icon: Send },
  feishu: { label: "飞书 / Lark", tag: "飞书", protocol: "长连接 / Webhook", icon: Plane },
  dingtalk: { label: "钉钉", tag: "钉钉", protocol: "Stream 长连接", icon: Workflow },
  discord: { label: "Discord", tag: "Discord", protocol: "Gateway v10", icon: Gamepad2 },
} satisfies Record<ImChannel, { label: string; tag: string; protocol: string; icon: LucideIcon }>;

export const imChannels = Object.keys(imPlatforms) as ImChannel[];

export function isImChannel(channel: string): channel is ImChannel {
  return Object.hasOwn(imPlatforms, channel);
}

export function channelLabel(channel: string) {
  return isImChannel(channel) ? imPlatforms[channel].label : channel === "web" ? "网页" : channel;
}

export function channelState(status?: Pick<ChannelStatus, "enabled" | "connected">) {
  if (!status) return { id: "unknown", label: "未报告", tone: "neutral" } as const;
  if (!status.enabled) return { id: "disabled", label: "未启用", tone: "neutral" } as const;
  return status.connected ? { id: "connected", label: "已连接", tone: "success" } as const
    : { id: "waiting", label: "已启用未连接", tone: "warning" } as const;
}
