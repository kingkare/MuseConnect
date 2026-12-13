import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import {
  Activity, BellRing, ChevronRight, Compass, Info, LayoutGrid, LogOut, Menu, MessageSquare,
  Monitor, Moon, Network, Plug, ShieldCheck, SlidersHorizontal, SquareTerminal, Sun, UsersRound,
} from "lucide-react";
import { motion } from "motion/react";
import { Button } from "@/components/motion/button/base";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import type { StreamState } from "@/hooks/use-live-activity";
import type { Theme } from "@/hooks/use-theme";
import { versionLabel } from "@/lib/presentation";
import { Mark, StreamIndicator } from "./primitives";

const navGroups = [
  { id: "core", title: "控制台", items: [
    { id: "overview", path: "/", title: "总览", icon: LayoutGrid },
    { id: "chat", path: "/chat", title: "对话台", icon: MessageSquare },
    { id: "info", path: "/info", title: "信息查询", icon: Compass },
    { id: "approvals", path: "/approvals", title: "审批管理", icon: ShieldCheck },
    { id: "activity", path: "/activity", title: "实时日志", icon: Activity },
  ] },
  { id: "platforms", title: "平台与自动化", items: [
    { id: "push", path: "/push", title: "主动推送", icon: BellRing },
    { id: "acp", path: "/acp", title: "ACP 接入", icon: SquareTerminal },
    { id: "api-access", path: "/api-access", title: "API 接入", icon: Plug },
  ] },
  { id: "system", title: "系统", items: [
    { id: "settings", path: "/settings", title: "系统设置", icon: SlidersHorizontal },
    { id: "cookie", path: "/cookie", title: "账号管理", icon: UsersRound },
    { id: "proxy", path: "/proxy", title: "网络代理", icon: Network },
    { id: "about", path: "/about", title: "关于与更新", icon: Info },
  ] },
] as const;
type NavPage = typeof navGroups[number]["items"][number];
const pages = navGroups.flatMap<NavPage>(({ items }) => items);
type Page = NavPage["id"];

function readPage(): Page {
  const path = location.pathname.replace(/\/$/, "") || "/";
  return pages.find((page) => page.path === path)?.id ?? "overview";
}

export function usePage(confirmLeave: () => boolean) {
  const [page, setPage] = useState(readPage);
  const position = useRef<number>(history.state?.consoleIndex ?? 0);
  useEffect(() => {
    history.replaceState({ ...history.state, consoleIndex: position.current }, "");
    function read(event: PopStateEvent) {
      const next = readPage();
      const index = event.state?.consoleIndex ?? 0;
      if (next !== page && !confirmLeave()) {
        // Return to the original history entry without dropping the forward stack.
        const delta = position.current - index;
        if (delta) history.go(delta);
        else history.replaceState({ consoleIndex: position.current }, "", pages.find((p) => p.id === page)?.path);
        return;
      }
      position.current = index;
      setPage(next);
    }
    addEventListener("popstate", read);
    return () => removeEventListener("popstate", read);
  }, [page, confirmLeave]);
  useEffect(() => {
    document.title = `${pages.find(({ id }) => id === page)?.title} | MuseConnect 控制台`;
  }, [page]);
  return {
    page,
    go: (next: Page) => {
      const target = pages.find(({ id }) => id === next);
      if (next === page) return true;
      if (!target || !confirmLeave()) return false;
      history.pushState({ consoleIndex: ++position.current }, "", target.path);
      setPage(next);
      return true;
    },
  };
}

const themeOptions = [
  { id: "light", label: "浅色主题", icon: Sun },
  { id: "dark", label: "深色主题", icon: Moon },
  { id: "system", label: "跟随系统", icon: Monitor },
] as const;

interface ShellProps {
  children: ReactNode;
  accountMenu: ReactNode;
  page: Page;
  go: (next: Page) => void;
  stream: StreamState;
  pending?: number;
  connectedChannels?: number;
  version: string;
  hasUpdate: boolean;
  theme: Theme;
  setTheme: (theme: Theme) => void;
  onLogout?: () => void;
}

export function Shell({
  children, accountMenu, page, go, stream, pending, connectedChannels, version, hasUpdate, theme, setTheme, onLogout,
}: ShellProps) {
  const [drawer, setDrawer] = useState(false);
  const workspace = useRef<HTMLElement>(null);
  const pageTitle = pages.find(({ id }) => id === page)?.title;
  useLayoutEffect(() => { workspace.current?.scrollTo(0, 0); }, [page]);
  // Release the mobile dialog and its focus trap when the full nav returns.
  useEffect(() => {
    const desktop = matchMedia("(min-width: 900px)");
    const closeOnDesktop = () => { if (desktop.matches) setDrawer(false); };
    desktop.addEventListener("change", closeOnDesktop);
    return () => desktop.removeEventListener("change", closeOnDesktop);
  }, []);

  function navigate(event: MouseEvent<HTMLAnchorElement>, id: Page) {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    go(id);
    setDrawer(false);
  }

  const sidebar = (scope: string) => (
    <>
      <a href="/" className="wordmark" onClick={(event) => navigate(event, "overview")}>
        <Mark />
        <span>MuseConnect<span className="wordmark-subtitle">控制台</span></span>
      </a>
      <nav className="main-nav" aria-label="控制台导航">
        {navGroups.map(({ id: group, title, items }) => (
          <div className="nav-group" role="group" key={group} aria-labelledby={`nav-${scope}-${group}`}>
            <div className="nav-group-heading">
              <span id={`nav-${scope}-${group}`}>{title}</span>
              {group === "platforms" && connectedChannels !== undefined && (
                <span className="nav-online" data-online={connectedChannels > 0} title={`${connectedChannels} 个 IM 渠道已连接`}>
                  {connectedChannels} 在线
                </span>
              )}
            </div>
            {items.map(({ id, path, icon: Icon, title }) => (
              <a key={id} href={path} onClick={(event) => navigate(event, id)} aria-current={id === page ? "page" : undefined}>
                {id === page && <motion.span className="nav-selection" layoutId={`nav-selection-${scope}-${group}`}
                  transition={{ type: "spring", stiffness: 420, damping: 36 }} />}
                <Icon size={17} strokeWidth={1.75} aria-hidden="true" />
                <span>{title}</span>
                {id === "approvals" && !!pending && <span className="nav-count" aria-label={`${pending} 条待审批`}>{pending}</span>}
              </a>
            ))}
          </div>
        ))}
      </nav>
      <div className="nav-footer">
        <div className="theme-control" role="group" aria-label="界面主题">
          {themeOptions.map(({ id, label, icon: Icon }) => (
            <Button key={id} variant="ghost" size="icon" aria-label={label} aria-pressed={theme === id} title={label}
              onClick={() => setTheme(id)} className="theme-option">
              <Icon size={16} />
            </Button>
          ))}
        </div>
        {onLogout && <Button variant="ghost" size="sm" className="logout" onClick={onLogout}><LogOut size={16} />退出登录</Button>}
      </div>
    </>
  );

  return (
    <div className="app-shell">
      <a className="skip-link" href="#workspace">跳到工作区</a>
      <aside className="sidebar desktop-sidebar">{sidebar("desktop")}</aside>
      <div className="workspace">
        <header className="topbar">
          <div className="topbar-start">
            <Sheet open={drawer} onOpenChange={setDrawer}>
              <SheetTrigger asChild>
                <Button variant="ghost" size="icon" className="mobile-menu" aria-label="打开导航">
                  <Menu size={20} />
                </Button>
              </SheetTrigger>
              <SheetContent side="left" className="sidebar nav-drawer" aria-describedby={undefined}>
                <SheetTitle className="sr-only">控制台导航</SheetTitle>
                {sidebar("mobile")}
              </SheetContent>
            </Sheet>
            <span className="breadcrumb-root">控制台</span>
            <ChevronRight className="breadcrumb-divider" size={13} aria-hidden="true" />
            <span className="breadcrumb-page">{pageTitle}</span>
          </div>
          <div className="topbar-end">
            {accountMenu}
            <StreamIndicator state={stream} />
            <span className="version" aria-label={`版本 ${version}`}>{versionLabel(version)}</span>
            {hasUpdate && <a className="update-pill" href="/about" onClick={(event) => navigate(event, "about")}>有新版本</a>}
          </div>
        </header>
        <motion.main ref={workspace} layoutScroll className="workspace-main" id="workspace" tabIndex={-1}>{children}</motion.main>
      </div>
    </div>
  );
}
