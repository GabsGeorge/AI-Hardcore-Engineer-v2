import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";
import { Card, Spinner, StatusBadge } from "@/design";
import { useSession, type Role } from "@/app/session";
import { api } from "@/lib/api";

/**
 * Start page of the portal (`/home`), for every role: a greeting, what is waiting for the person
 * right now, and one card per screen the role can open.
 *
 * The cards are fixed per role and never depend on a request. The "right now" panel reads an
 * endpoint the role's own screens already use; if that request fails, the panel says so and the
 * cards stay, because a start page that disappears with one failed request leaves no way on.
 */

type TileKey =
  | "chat"
  | "history"
  | "privacy"
  | "queue"
  | "accounts"
  | "merchants"
  | "queueOverview"
  | "audit";

const tilesByRole: Record<Role, Array<{ to: string; key: TileKey }>> = {
  merchant: [
    { to: "/chat", key: "chat" },
    { to: "/history", key: "history" },
    { to: "/privacy", key: "privacy" },
  ],
  operator: [{ to: "/queue", key: "queue" }],
  admin: [
    { to: "/queue", key: "queue" },
    { to: "/admin/accounts", key: "accounts" },
    { to: "/admin/merchants", key: "merchants" },
    { to: "/admin/queue", key: "queueOverview" },
    { to: "/admin/audit", key: "audit" },
  ],
};

const focusRing =
  "rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-support";

export function HomePage() {
  const { t } = useTranslation();
  const session = useSession();
  const account = session.data;
  if (!account) {
    return null; // AuthGuard renders this page only with a session
  }
  return (
    <div className="flex flex-col gap-6">
      <header>
        <h1 className="text-display text-ink-900">
          {t("home.greeting", { name: account.display_name })}
        </h1>
        <p className="text-body text-ink-500">{t(`home.subtitle.${account.role}`)}</p>
      </header>

      {account.role === "merchant" ? <RecentConversations /> : <QueueNow />}

      <section aria-labelledby="home-shortcuts" className="flex flex-col gap-3">
        <h2 id="home-shortcuts" className="text-heading text-ink-900">
          {t("home.shortcuts")}
        </h2>
        <ul className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {tilesByRole[account.role].map((tile) => (
            <li key={tile.key}>
              <Link to={tile.to} className={`block h-full ${focusRing}`}>
                <Card className="flex h-full flex-col gap-2 hover:bg-surface-200">
                  <h3 className="text-heading text-ink-900">{t(`home.tiles.${tile.key}.title`)}</h3>
                  <p className="text-body text-ink-500">{t(`home.tiles.${tile.key}.body`)}</p>
                </Card>
              </Link>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

function Panel({
  id,
  title,
  action,
  children,
}: {
  id: string;
  title: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3">
        <h2 id={id} className="text-heading text-ink-900">
          {title}
        </h2>
        {action}
      </div>
      {children}
    </section>
  );
}

function Loading() {
  const { t } = useTranslation();
  return (
    <div className="flex items-center gap-2 text-ink-500">
      <Spinner /> <span>{t("app.loading")}</span>
    </div>
  );
}

type HandoffStatus = "none" | "awaiting_human" | "resolved" | "expired";
type ConversationSummary = {
  id: string;
  last_activity_at: string;
  handoff_status: HandoffStatus;
  last_message_preview: string;
};

const RECENT = 3;

/** Merchant: the latest conversations, each a link back into the chat. */
function RecentConversations() {
  const { t, i18n } = useTranslation();
  const query = useQuery<{ items: ConversationSummary[] }>({
    queryKey: ["home", "recent-conversations"],
    queryFn: () => api.get(`/v1/me/conversations?limit=${RECENT}`),
  });
  const items = query.data?.items ?? [];
  return (
    <Panel
      id="home-recent"
      title={t("home.recent.title")}
      action={
        items.length > 0 ? (
          <Link to="/history" className={`text-label text-brand hover:underline ${focusRing}`}>
            {t("home.recent.all")}
          </Link>
        ) : undefined
      }
    >
      {query.isLoading ? (
        <Loading />
      ) : query.isError ? (
        <p role="status" className="text-body text-ink-500">
          {t("home.recent.unavailable")}
        </p>
      ) : items.length === 0 ? (
        <p className="text-body text-ink-500">{t("home.recent.empty")}</p>
      ) : (
        <ul className="flex flex-col gap-2">
          {items.map((item) => (
            <li key={item.id}>
              <Link to={`/chat/${item.id}`} className={`block ${focusRing}`}>
                <Card className="hover:bg-surface-200">
                  <div className="flex items-center justify-between gap-3">
                    <span className="text-label text-ink-400">
                      {new Intl.DateTimeFormat(i18n.language, {
                        dateStyle: "short",
                        timeStyle: "short",
                      }).format(new Date(item.last_activity_at))}
                    </span>
                    {item.handoff_status === "awaiting_human" ? (
                      <StatusBadge tone="warning">{t("history.status.awaiting_human")}</StatusBadge>
                    ) : null}
                  </div>
                  <p className="mt-2 line-clamp-1 text-body text-ink-700">
                    {item.last_message_preview || t("history.noPreview")}
                  </p>
                </Card>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

const QUEUE_LIMIT = 100;

/** Operator and admin: how many conversations are waiting for a human right now. */
function QueueNow() {
  const { t } = useTranslation();
  const query = useQuery<{ items: unknown[] }>({
    queryKey: ["home", "queue-now"],
    queryFn: () => api.get(`/v1/handoffs?status=awaiting_human&limit=${QUEUE_LIMIT}`),
  });
  const count = query.data?.items.length ?? 0;
  return (
    <Panel id="home-queue" title={t("home.queueNow.title")}>
      {query.isLoading ? (
        <Loading />
      ) : query.isError ? (
        <p role="status" className="text-body text-ink-500">
          {t("home.queueNow.unavailable")}
        </p>
      ) : (
        <Card className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-body text-ink-700">
            {count === 0
              ? t("home.queueNow.none")
              : count >= QUEUE_LIMIT
                ? t("home.queueNow.atLeast", { count })
                : count === 1
                  ? t("home.queueNow.one")
                  : t("home.queueNow.many", { count })}
          </p>
          <Link to="/queue" className={`text-label text-brand hover:underline ${focusRing}`}>
            {t("home.queueNow.open")}
          </Link>
        </Card>
      )}
    </Panel>
  );
}
