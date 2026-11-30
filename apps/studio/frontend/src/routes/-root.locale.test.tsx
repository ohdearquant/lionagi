import { act, type ComponentType, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { useTranslations } from "use-intl";
import { expect, it, vi } from "vitest";
import { Route } from "./__root";

vi.mock("@/components/shell/NoDaemonGate", () => ({
  default: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("@/components/shell/AppShell", () => ({
  default: function TestAppShell({ onLocaleChange }: { onLocaleChange: (code: string) => void }) {
    const t = useTranslations("shell.rail");
    return <button onClick={() => onLocaleChange("ar")}>{t("library")}</button>;
  },
}));

it("renders the saved locale and switches the real provider, document and cookie together", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const oldLang = document.documentElement.lang;
  const oldDir = document.documentElement.dir;
  document.cookie = "NEXT_LOCALE=fr;path=/";
  const container = document.createElement("div");
  const root = createRoot(container);
  const Shell = Route.options.component as ComponentType;
  try {
    await act(async () => root.render(<Shell />));
    await vi.waitFor(() => expect(container.textContent).toBe("Bibliothèque"));
    expect(document.documentElement.lang).toBe("fr");
    await act(async () => container.querySelector("button")!.click());
    expect(container.textContent).toBe("المكتبة");
    expect(document.documentElement.lang).toBe("ar");
    expect(document.documentElement.dir).toBe("rtl");
    expect(document.cookie).toContain("NEXT_LOCALE=ar");
  } finally {
    act(() => root.unmount());
    document.cookie = "NEXT_LOCALE=;path=/;max-age=0";
    document.documentElement.lang = oldLang;
    document.documentElement.dir = oldDir;
    vi.unstubAllGlobals();
  }
});
