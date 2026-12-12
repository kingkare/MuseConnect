import { useRef, useState } from "react";
import { Archive, Ellipsis, Pencil, Pin, PinOff } from "lucide-react";
import { Dialog, DropdownMenu } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { errorText, type ChatAction } from "@/lib/api";
import type { MuseSession } from "@/lib/contracts";
import { Trouble, type Notify } from "./primitives";

export function SessionActions({ session, busy, replying, update, notify }: {
  session: MuseSession; busy: boolean; replying: boolean; notify: Notify;
  update: (action: ChatAction, title?: string) => Promise<void>;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const [dialog, setDialog] = useState<"rename" | "archive">();
  const [title, setTitle] = useState("");
  const [error, setError] = useState("");
  const rename = dialog === "rename";

  function open(action: "rename" | "archive") {
    setTitle(session.title);
    setError("");
    setDialog(action);
  }

  async function apply(action: ChatAction) {
    setError("");
    try {
      await update(action, action === "rename" ? title.trim() : undefined);
      setDialog(undefined);
    } catch (failure) {
      const message = errorText(failure, "更新对话失败，请重试。");
      if (dialog) setError(message);
      else notify({ title: message, status: "error" });
    }
  }

  return <>
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <Button ref={trigger} size="icon" variant="ghost" disabled={busy} aria-label="对话操作" title="对话操作">
          <Ellipsis size={18} />
        </Button>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className="menu-surface chat-actions-menu" align="end" sideOffset={6} collisionPadding={10}>
          <DropdownMenu.Item onSelect={() => open("rename")}><Pencil size={16} />重命名</DropdownMenu.Item>
          <DropdownMenu.Item onSelect={() => void apply(session.pinned ? "unpin" : "pin")}>
            {session.pinned ? <PinOff size={16} /> : <Pin size={16} />}{session.pinned ? "取消置顶" : "置顶"}
          </DropdownMenu.Item>
          <DropdownMenu.Item disabled={replying} onSelect={() => open("archive")}>
            <Archive size={16} />归档对话
          </DropdownMenu.Item>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
    <Dialog.Root open={!!dialog} onOpenChange={(next) => { if (!next && !busy) setDialog(undefined); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="proxy-dialog-overlay" />
        <Dialog.Content className="panel proxy-dialog session-dialog" aria-describedby={rename ? undefined : "archive-detail"}
          onCloseAutoFocus={(event) => { event.preventDefault(); trigger.current?.focus(); }}>
          <form onSubmit={(event) => {
            event.preventDefault();
            if (dialog && !busy) void apply(dialog);
          }}>
            <Dialog.Title>{rename ? "重命名对话" : "归档此对话？"}</Dialog.Title>
            {rename
              ? <input aria-label="对话名称" required autoFocus readOnly={busy} value={title} onFocus={(e) => e.target.select()}
                  onChange={(event) => { setTitle(event.target.value); setError(""); }} />
              : <Dialog.Description id="archive-detail">“{session.title}”将移至「已归档」，恢复后可继续聊天。</Dialog.Description>}
            {error && <Trouble>{error}</Trouble>}
            <div className="proxy-dialog-actions">
              <Dialog.Close asChild><Button variant="outline" disabled={busy}>取消</Button></Dialog.Close>
              <Button type="submit" disabled={busy || (rename && (!title.trim() || title.trim() === session.title))}>
                {busy ? "正在更新…" : rename ? "保存名称" : "确认归档"}
              </Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  </>;
}
