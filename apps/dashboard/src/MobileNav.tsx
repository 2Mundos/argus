import { type ReactNode, useEffect, useRef, useState } from "react";
import type { Route } from "./App";
import { Icon, isCurrent, NavLink, SIGN_OUT_ICON } from "./PrimaryNav";
import { TABS, type Tab } from "./pages";

const MORE_ICON = "M4 7h16M4 12h16M4 17h16";

/** The tab bar for small screens; the pages without a tab are in its More sheet. */
export function MobileNav({
  route,
  awaiting,
  openDecisions,
  orchestrator,
  onSignOut,
  children,
}: {
  route: Route;
  awaiting?: number;
  openDecisions?: number;
  orchestrator: boolean;
  onSignOut: () => void;
  /** Shown in the sheet between the pages and Sign out. */
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const more = useRef<HTMLButtonElement>(null);
  const sheet = useRef<HTMLDivElement>(null);
  const tabs: Tab[] = ["dashboard", "tasks", "inbox", orchestrator ? "chat" : "workers"];
  const rest = (Object.keys(TABS) as Tab[]).filter(
    (tab) => !tabs.includes(tab) && (tab !== "chat" || orchestrator),
  );
  const counts: Partial<Record<Tab, number>> = { tasks: awaiting, inbox: openDecisions };
  const close = () => setOpen(false);
  const link = (tab: Tab) => (
    <NavLink
      key={tab}
      href={`#${tab}`}
      label={TABS[tab]}
      current={isCurrent(`#${tab}`, route)}
      count={counts[tab]}
      onClick={close}
    />
  );

  useEffect(() => {
    if (!open) return;
    const opener = more.current;
    sheet.current?.querySelector("a")?.focus();
    return () => opener?.focus();
  }, [open]);

  return (
    <>
      <nav className="tab-bar" aria-label="Tabs">
        {tabs.map(link)}
        <button
          ref={more}
          type="button"
          aria-haspopup="dialog"
          aria-expanded={open}
          aria-current={rest.some((tab) => tab === route.tab) ? "page" : undefined}
          onClick={() => setOpen(true)}
        >
          <Icon d={MORE_ICON} />
          <span className="nav-text">More</span>
        </button>
      </nav>
      {open && (
        <div
          className="overlay more-overlay"
          onClick={(event) => event.target === event.currentTarget && close()}
          onKeyDown={(event) => {
            if (event.key !== "Escape") return;
            event.stopPropagation();
            close();
          }}
        >
          <div ref={sheet} className="more-sheet" role="dialog" aria-modal="true" aria-label="More">
            <nav aria-label="More pages">{rest.map(link)}</nav>
            {children}
            <button type="button" className="nav-signout" onClick={onSignOut}>
              <Icon d={SIGN_OUT_ICON} />
              <span className="nav-text">Sign out</span>
            </button>
          </div>
        </div>
      )}
    </>
  );
}
