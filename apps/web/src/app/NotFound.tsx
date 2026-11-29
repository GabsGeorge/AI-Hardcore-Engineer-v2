import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

export function NotFound() {
  const { t } = useTranslation();
  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col items-center justify-center gap-4 p-8 text-center">
      <h1 className="text-display text-ink-900">{t("notFound.title")}</h1>
      <p className="text-body text-ink-500">{t("notFound.body")}</p>
      {/* "/" sends a signed-in person to their start screen and anyone else to the login. */}
      <Link
        to="/"
        className="rounded-md text-label text-brand hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-support"
      >
        {t("notFound.home")}
      </Link>
    </main>
  );
}
