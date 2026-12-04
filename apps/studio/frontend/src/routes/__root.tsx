import { createRootRoute, Outlet } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { IntlProvider } from "use-intl";
import AppShell from "@/components/shell/AppShell";
import NoDaemonGate from "@/components/shell/NoDaemonGate";
import { applyDocumentLocale, getLocaleFromCookie, LOCALES } from "@/i18n/locales";
import "../globals.css";

import { messagesForLocale } from "@/i18n/messages";

// LOCALES (src/i18n/locales.ts) is the single source of truth for which
// codes are valid — derived here, not hand-copied, so dropping a locale
// there also removes it from the language switcher.
const VALID_LOCALES: readonly string[] = LOCALES.map((l) => l.code);

function RootComponent() {
  const [locale, setLocale] = useState<string>(getLocaleFromCookie);
  const messages = messagesForLocale(locale);

  useEffect(() => {
    applyDocumentLocale(locale);
  }, [locale]);

  function handleLocaleChange(next: string) {
    if (VALID_LOCALES.includes(next)) {
      document.cookie = `NEXT_LOCALE=${next};path=/;max-age=31536000;SameSite=Lax`;
      setLocale(next);
    }
  }

  return (
    <IntlProvider locale={locale} messages={messages}>
      <NoDaemonGate>
        <AppShell onLocaleChange={handleLocaleChange}>
          <Outlet />
        </AppShell>
      </NoDaemonGate>
    </IntlProvider>
  );
}

export const Route = createRootRoute({
  component: RootComponent,
});
