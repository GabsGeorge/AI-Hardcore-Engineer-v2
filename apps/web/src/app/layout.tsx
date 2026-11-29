import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Link, NavLink, Outlet, useNavigate } from "react-router-dom";
import { Avatar, Button, Logo } from "@/design";
import { api, isApiError } from "@/lib/api";
import { setLanguage, type Language } from "@/lib/i18n";
import { useSession, type Role } from "./session";

type NavItem = { to: string; key: "home" | "chat" | "history" | "queue" | "admin" | "privacy" };

// The same menu on every screen: the start page first, then the role's own screens.
const HOME: NavItem = { to: "/home", key: "home" };
const linksByRole: Record<Role, NavItem[]> = {
  merchant: [
    HOME,
    { to: "/chat", key: "chat" },
    { to: "/history", key: "history" },
    { to: "/privacy", key: "privacy" },
  ],
  operator: [HOME, { to: "/queue", key: "queue" }],
  admin: [HOME, { to: "/queue", key: "queue" }, { to: "/admin", key: "admin" }],
};

export function AppLayout() {
  const { t, i18n } = useTranslation();
  const session = useSession();
  const navigate = useNavigate();
  const client = useQueryClient();
  const account = session.data ?? null;

  async function signOut() {
    try {
      await api.post("/v1/auth/logout");
    } catch (err) {
      if (!isApiError(err)) {
        throw err;
      }
    }
    client.setQueryData(["session"], null);
    navigate("/login", { replace: true });
  }

  const otherLang: Language = i18n.language === "pt" ? "en" : "pt";

  return (
    <div className="flex min-h-screen flex-col bg-page text-ink-700">
      <header className="border-b border-line bg-surface-100">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3 sm:px-8">
          <div className="flex items-center gap-6">
            {account !== null ? (
              <Link
                to="/home"
                className="rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-support"
              >
                <Logo />
              </Link>
            ) : (
              <Logo />
            )}
            <nav aria-label={t("app.nav")} className="hidden gap-4 sm:flex">
              {(account !== null ? linksByRole[account.role] : []).map((link) => (
                <NavLink
                  key={link.to}
                  to={link.to}
                  className={({ isActive }) =>
                    `text-label ${isActive ? "text-brand" : "text-ink-500 hover:text-ink-700"}`
                  }
                >
                  {t(`nav.${link.key}`)}
                </NavLink>
              ))}
            </nav>
          </div>
          <div className="flex items-center gap-3">
            <button
              onClick={() => setLanguage(otherLang)}
              className="text-label text-ink-500 hover:text-ink-700"
            >
              {otherLang.toUpperCase()}
            </button>
            {account !== null ? (
              <>
                <Avatar name={account.display_name} />
                <span className="hidden text-label text-ink-500 sm:inline">
                  {account.display_name}
                </span>
                <Button intent="ghost" size="sm" onClick={() => void signOut()}>
                  {t("app.signOut")}
                </Button>
              </>
            ) : null}
          </div>
        </div>
        {account !== null ? (
          <nav
            aria-label={t("app.navMobile")}
            className="flex gap-4 overflow-x-auto border-t border-line px-4 py-2 sm:hidden"
          >
            {linksByRole[account.role].map((link) => (
              <NavLink
                key={link.to}
                to={link.to}
                className={({ isActive }) =>
                  `whitespace-nowrap text-label ${isActive ? "text-brand" : "text-ink-500 hover:text-ink-700"}`
                }
              >
                {t(`nav.${link.key}`)}
              </NavLink>
            ))}
          </nav>
        ) : null}
      </header>
      <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-8">
        <Outlet />
      </main>
    </div>
  );
}
