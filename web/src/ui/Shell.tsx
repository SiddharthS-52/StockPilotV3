import { useEffect, useRef } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "../auth/AuthProvider";
import { useI18n } from "../i18n";
import { NAV } from "../routes";
import { atLeast } from "../state/roles";
import { useReady, useWorkspace } from "../state/Workspace";
import { Icon } from "./Icon";

function initials(name: string): string {
  return name.split(/\s+/).filter(Boolean).slice(0, 2).map((part) => part[0]?.toUpperCase() ?? "").join("") || "?";
}

export function Shell() {
  const { t } = useI18n();
  const { signOut } = useAuth();
  const { change } = useWorkspace();
  const { me, organisation, store, stores, role } = useReady();
  const items = NAV.filter((entry) => atLeast(role, entry.minimum));
  const canSwitch = me.organisations.length > 1 || stores.length > 1;
  const menu = useRef<HTMLDetailsElement>(null);
  const { pathname } = useLocation();

  useEffect(() => {
    if (menu.current) menu.current.open = false;          // a menu opened on one screen should not still be open on the next
  }, [pathname]);

  useEffect(() => {                                         // Escape, or a click anywhere else, closes the menu (Escape returns focus to its button)
    const close = (event: KeyboardEvent | MouseEvent) => {
      const details = menu.current;
      if (!details?.open) return;
      if (event instanceof KeyboardEvent) {
        if (event.key !== "Escape") return;
        details.open = false;
        details.querySelector("summary")?.focus();
      } else if (!details.contains(event.target as Node)) details.open = false;
    };
    document.addEventListener("keydown", close);
    document.addEventListener("click", close);
    return () => {
      document.removeEventListener("keydown", close);
      document.removeEventListener("click", close);
    };
  }, []);

  const who = me.name ?? me.email ?? "";
  return (
    <div className="app">
      <a className="skip-link" href="#main">{t("shell.skip")}</a>
      <header className="topbar">
        <span className="brand">StockPilot</span>
        <div className="where">
          <span className="where-org">{organisation.name}</span>
          <span className="where-store">{store.name}</span>
        </div>
        <details className="account" ref={menu}>
          <summary aria-label={t("account.menu", { name: who })}><span className="avatar" aria-hidden="true">{initials(who)}</span></summary>
          <div className="account-panel">
            <p className="account-name">{who}</p>
            {me.email && me.name ? <p className="muted small">{me.email}</p> : null}
            <p className="muted small">{t(`role.${role}`)}</p>
            {canSwitch ? <button type="button" className="button wide" onClick={change}>{t("account.switch")}</button> : null}
            <button type="button" className="button wide" onClick={() => void signOut()}>{t("account.signOut")}</button>
          </div>
        </details>
      </header>
      <nav className="nav" aria-label={t("nav.label")}>
        <ul>
          {items.map((entry) => (
            <li key={entry.path}>
              <NavLink to={entry.path} end={entry.path === "/"} className={({ isActive }) => (isActive ? "nav-link active" : "nav-link")}>
                <Icon name={entry.icon} />
                <span>{t(entry.label)}</span>
              </NavLink>
            </li>
          ))}
        </ul>
      </nav>
      <main id="main" className="main">
        <Outlet />
      </main>
    </div>
  );
}
