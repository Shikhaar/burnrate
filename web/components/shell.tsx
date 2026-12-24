"use client";

import clsx from "clsx";
import {
  BarChart3,
  Compass,
  Flame,
  Lightbulb,
  ListOrdered,
  LogOut,
  Menu,
  Moon,
  Scale,
  Settings,
  Sun,
  Tags,
  TrendingUp,
  Wallet,
  Waypoints,
  X,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { API_NAME, API_URL, useMeta } from "@/lib/api";
import { logout, ROLE_LABEL, useMe, usePermissions } from "@/lib/auth";
import { RANGE_OPTIONS, useDays } from "@/lib/use-days";
import { Badge, Segmented } from "./ui";

const NAV = [
  { href: "/", label: "Overview", icon: BarChart3 },
  { href: "/explore", label: "Explore", icon: Compass },
  { href: "/requests", label: "Requests", icon: ListOrdered },
  { href: "/traces", label: "Traces", icon: Waypoints },
  { href: "/budgets", label: "Budgets", icon: Wallet },
  { href: "/forecast", label: "Anomalies & Forecast", icon: TrendingUp },
  { href: "/reconciliation", label: "Reconciliation", icon: Scale },
  { href: "/insights", label: "Insights", icon: Lightbulb },
  { href: "/pricing", label: "Pricing", icon: Tags },
  { href: "/settings", label: "Settings", icon: Settings },
] as const;

/** Nav items a role can't use are hidden (the API enforces the same rules). */
function useNav() {
  const perms = usePermissions();
  return NAV.filter(({ href }) => {
    if (href === "/settings") return perms.isAdmin;
    if (href === "/reconciliation") return !perms.scoped; // provider bills span every team
    return true;
  });
}

/** Pages whose data does not depend on the reporting window. */
const RANGELESS = new Set(["/pricing", "/insights", "/budgets", "/requests", "/settings"]);

export function Logo({ className }: { className?: string }) {
  return (
    <span className={clsx("flex items-center gap-2", className)}>
      <span className="grid size-7 place-items-center rounded-lg bg-gradient-to-br from-amber-400 via-orange-500 to-red-500 text-white shadow-sm shadow-orange-500/30">
        <Flame className="size-4" strokeWidth={2.5} aria-hidden />
      </span>
      <span className="text-[15px] font-semibold tracking-tight text-fg">Burnrate</span>
    </span>
  );
}

function NavLinks({ onNavigate }: { onNavigate?: () => void }) {
  const pathname = usePathname();
  const params = useSearchParams();
  const days = params.get("days");
  const nav = useNav();
  return (
    <nav className="flex flex-col gap-0.5" aria-label="Main">
      {nav.map(({ href, label, icon: Icon }) => {
        const active = href === "/" ? pathname === "/" : pathname.startsWith(href);
        const to = days ? `${href}?days=${days}` : href;
        return (
          <Link
            key={href}
            href={to}
            onClick={onNavigate}
            aria-current={active ? "page" : undefined}
            className={clsx(
              "group flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13px] font-medium transition-colors",
              active ? "bg-surface-2 text-fg" : "text-muted hover:bg-surface-2/60 hover:text-fg",
            )}
          >
            <Icon className={clsx("size-4 shrink-0", active ? "text-accent" : "text-subtle group-hover:text-fg-2")} aria-hidden />
            <span className="truncate">{label}</span>
          </Link>
        );
      })}
    </nav>
  );
}

/** What the amounts are, when they aren't simply spend (see useSpendWords). The demo names real companies, so it says it is made up. */
function DataNote() {
  const { data } = useMeta();
  if (data?.local) {
    return (
      <span title="What your usage would cost at public API prices. On a subscription you pay your plan's price instead.">
        <Badge>At API prices</Badge>
      </span>
    );
  }
  if (!data?.demo) return null;
  return (
    <span title="All of this data is made up, including the bills">
      <Badge tone="accent">Example data</Badge>
    </span>
  );
}

function SidebarFooter() {
  let host = API_NAME;
  try {
    host = new URL(API_URL).host;
  } catch {
    /* keep raw */
  }
  return (
    <div className="mt-auto space-y-3 border-t border-border pt-3">
      <div className="rounded-lg border border-border bg-surface-2/50 p-3">
        <p className="text-[11px] font-medium uppercase tracking-wide text-subtle">API</p>
        <p className="mt-0.5 truncate font-mono text-[12px] text-fg-2" title={API_NAME}>
          {host}
        </p>
      </div>
      <UserMenu />
    </div>
  );
}

function UserMenu() {
  const { data: me } = useMe();
  const user = me?.user;
  if (!user) return <p className="px-1 text-[11px] text-subtle">AI spend intelligence</p>;
  const signOut = async () => {
    try {
      await logout();
    } finally {
      // Full reload on purpose: drops every cached response from the signed-out session.
      // eslint-disable-next-line @next/next/no-location-assign-relative-destination
      window.location.assign("/login");
    }
  };
  return (
    <div className="flex items-center gap-2 px-1">
      <span className="grid size-7 shrink-0 place-items-center rounded-full bg-surface-2 text-[11px] font-semibold uppercase text-fg-2" aria-hidden>
        {(user.name || user.email).slice(0, 1)}
      </span>
      <div className="min-w-0 flex-1">
        <p className="truncate text-[12px] font-medium text-fg" title={user.email}>
          {user.name || user.email}
        </p>
        <p className="truncate text-[11px] text-subtle">
          {ROLE_LABEL[user.role]}
          {user.teams ? ` · ${user.teams.join(", ")}` : ""}
        </p>
      </div>
      <button
        type="button"
        onClick={signOut}
        className="grid size-7 shrink-0 place-items-center rounded-lg text-muted hover:bg-surface-2 hover:text-fg"
        aria-label="Sign out"
        title="Sign out"
      >
        <LogOut className="size-4" aria-hidden />
      </button>
    </div>
  );
}

/* ---------------- Theme ---------------- */

type Theme = "light" | "dark";

function subscribeTheme(cb: () => void) {
  const obs = new MutationObserver(cb);
  obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  return () => obs.disconnect();
}
const getTheme = (): Theme => (document.documentElement.dataset.theme === "light" ? "light" : "dark");

export function useTheme(): Theme {
  return useSyncExternalStore(subscribeTheme, getTheme, () => "dark");
}

function ThemeToggle() {
  const theme = useTheme();
  const toggle = () => {
    const next: Theme = theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("burnrate-theme", next);
    } catch {
      /* storage blocked */
    }
  };
  return (
    <button
      type="button"
      onClick={toggle}
      aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
      title={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
      className="grid size-8 place-items-center rounded-lg border border-border bg-surface text-muted transition-colors hover:bg-surface-2 hover:text-fg"
    >
      {theme === "dark" ? <Sun className="size-4" aria-hidden /> : <Moon className="size-4" aria-hidden />}
    </button>
  );
}

function RangePicker() {
  const [days, setDays] = useDays();
  const pathname = usePathname();
  const disabled = RANGELESS.has(pathname);
  if (disabled) return null;
  return (
    <Segmented
      ariaLabel="Date range"
      value={days}
      onChange={setDays}
      options={RANGE_OPTIONS.map((d) => ({ value: d, label: `${d}d` }))}
    />
  );
}

function currentTitle(pathname: string) {
  const item = NAV.find((n) => (n.href === "/" ? pathname === "/" : pathname.startsWith(n.href)));
  return item?.label ?? "Burnrate";
}

/** The login page renders bare; everything else waits until we know the visitor may see it. */
export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  if (pathname === "/login" || pathname === "/invite") return <>{children}</>;
  return (
    <AuthGate>
      <Shell>{children}</Shell>
    </AuthGate>
  );
}

function AuthGate({ children }: { children: ReactNode }) {
  const { data: me, error } = useMe();
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const signedOut = me?.auth_required && !me.user;
  useEffect(() => {
    if (!signedOut) return;
    const qs = params.toString();
    router.replace(`/login?next=${encodeURIComponent(pathname + (qs ? `?${qs}` : ""))}`);
  }, [signedOut, pathname, params, router]);
  // API unreachable: show the app so each page can render its own "can't reach the API" state.
  if (error) return <>{children}</>;
  if (!me || signedOut) return <div className="min-h-dvh bg-bg" aria-busy="true" />;
  return <>{children}</>;
}

function Shell({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const pathname = usePathname();
  const menuButton = useRef<HTMLButtonElement>(null);
  const drawer = useRef<HTMLElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);

  // Close on navigation (adjusted during render rather than in an effect, to avoid a cascading re-render).
  const [lastPath, setLastPath] = useState(pathname);
  if (lastPath !== pathname) {
    setLastPath(pathname);
    setOpen(false);
  }

  // Modal drawer: focus moves in on open, Tab is trapped, Escape closes, focus returns to the menu button.
  useEffect(() => {
    if (open) {
      wasOpen.current = true;
      closeButton.current?.focus();
    } else if (wasOpen.current) {
      wasOpen.current = false;
      menuButton.current?.focus();
    }
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") return setOpen(false);
      if (e.key !== "Tab" || !drawer.current) return;
      const focusable = drawer.current.querySelectorAll<HTMLElement>("a[href], button:not([disabled])");
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last?.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <div className="min-h-dvh">
      {/* Desktop sidebar */}
      <aside className="fixed inset-y-0 left-0 z-30 hidden w-60 flex-col border-r border-border bg-surface px-3 py-4 lg:flex">
        <Link href="/" className="mb-6 px-1.5">
          <Logo />
        </Link>
        <NavLinks />
        <SidebarFooter />
      </aside>

      {/* Mobile drawer */}
      <div
        className={clsx("fixed inset-0 z-50 lg:hidden", open ? "pointer-events-auto" : "pointer-events-none")}
        aria-hidden={!open}
        inert={!open}
      >
        <div
          className={clsx("absolute inset-0 bg-black/50 backdrop-blur-[2px] transition-opacity", open ? "opacity-100" : "opacity-0")}
          onClick={() => setOpen(false)}
        />
        <aside
          ref={drawer}
          role="dialog"
          aria-modal="true"
          aria-label="Navigation"
          className={clsx(
            "absolute inset-y-0 left-0 flex w-72 max-w-[85vw] flex-col border-r border-border bg-surface px-3 py-4 transition-transform duration-200",
            open ? "translate-x-0" : "-translate-x-full",
          )}
        >
          <div className="mb-6 flex items-center justify-between px-1.5">
            <Logo />
            <button ref={closeButton} type="button" onClick={() => setOpen(false)} className="grid size-8 place-items-center rounded-lg text-muted hover:bg-surface-2" aria-label="Close menu">
              <X className="size-4" aria-hidden />
            </button>
          </div>
          <NavLinks onNavigate={() => setOpen(false)} />
          <SidebarFooter />
        </aside>
      </div>

      <div className="lg:pl-60">
        <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b border-border bg-bg/80 px-4 backdrop-blur-md sm:px-6">
          <button
            ref={menuButton}
            type="button"
            onClick={() => setOpen(true)}
            aria-expanded={open}
            className="grid size-8 place-items-center rounded-lg border border-border bg-surface text-muted hover:text-fg lg:hidden"
            aria-label="Open menu"
          >
            <Menu className="size-4" aria-hidden />
          </button>
          <Link href="/" className="lg:hidden" aria-label="Burnrate home">
            <span className="grid size-7 place-items-center rounded-lg bg-gradient-to-br from-amber-400 via-orange-500 to-red-500 text-white">
              <Flame className="size-4" strokeWidth={2.5} aria-hidden />
            </span>
          </Link>
          <div className="hidden min-w-0 items-center gap-1.5 text-sm sm:flex">
            <span className="text-subtle">Burnrate</span>
            <span className="text-subtle">/</span>
            <span className="truncate font-medium text-fg">{currentTitle(pathname)}</span>
          </div>
          <DataNote />
          <div className="ml-auto flex items-center gap-2">
            <RangePicker />
            <ThemeToggle />
          </div>
        </header>
        <main className="mx-auto w-full max-w-[1400px] px-4 py-6 sm:px-6 lg:py-8">{children}</main>
      </div>
    </div>
  );
}
