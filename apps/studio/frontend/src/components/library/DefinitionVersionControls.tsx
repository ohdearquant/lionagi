import { useTranslations } from "use-intl";
import Button from "@/components/ui/Button";
import type { DefinitionVersion } from "@/lib/api";

export function DefinitionHistory({
  versions,
  current,
  preview,
  onView,
}: {
  versions: DefinitionVersion[] | null;
  current: number | null;
  preview?: number;
  onView: (version: DefinitionVersion) => void;
}) {
  if (!versions?.length) return null;
  return (
    <div className="shrink-0 overflow-x-auto border-t border-edge">
      <div className="flex gap-0" style={{ minWidth: "max-content" }}>
        {[...versions]
          .sort((a, b) => b.version - a.version)
          .slice(0, 8)
          .map((v) => {
            const isCurrent = v.version === current;
            const isPreviewing = preview === v.version;
            return (
              <button
                key={v.id}
                type="button"
                onClick={() => onView(v)}
                className="flex flex-col gap-0.5 border-r border-edge px-3 py-2 text-left text-[length:var(--t-xs)]"
                style={{
                  background: isPreviewing ? "var(--surface-overlay)" : "transparent",
                  color: isCurrent ? "var(--accent)" : "var(--content-muted)",
                }}
              >
                <span className="font-data font-medium">
                  v{v.version}
                  {isCurrent ? " ●" : ""}
                </span>
                {v.message && (
                  <span className="max-w-[80px] truncate" title={v.message}>
                    {v.message}
                  </span>
                )}
              </button>
            );
          })}
      </div>
    </div>
  );
}

export function PreviewVersionActions({
  version,
  onRestore,
  onBack,
}: {
  version: number;
  onRestore: (version: number) => void;
  onBack: () => void;
}) {
  const t = useTranslations("library.drawer");
  return (
    <>
      <span className="text-[length:var(--t-xs)] text-content-muted">v{version}</span>
      <Button size="sm" variant="primary" onClick={() => onRestore(version)}>
        {t("restore")}
      </Button>
      <Button size="sm" variant="secondary" onClick={onBack}>
        {t("back")}
      </Button>
    </>
  );
}

export function EditDefinitionActions({
  commitMsg,
  onMessage,
  saving,
  onSave,
  onCancel,
}: {
  commitMsg: string;
  onMessage: (message: string) => void;
  saving: boolean;
  onSave: () => void;
  onCancel: () => void;
}) {
  const t = useTranslations("library.drawer");
  return (
    <>
      <input
        type="text"
        value={commitMsg}
        onChange={(e) => onMessage(e.target.value)}
        placeholder={t("commitPlaceholder")}
        className="w-36 rounded border border-edge bg-surface-overlay px-2 py-1 font-ui text-[length:var(--t-xs)] text-content-primary"
      />
      <Button size="sm" variant="primary" onClick={onSave} disabled={saving}>
        {saving ? t("saving") : t("save")}
      </Button>
      <Button size="sm" variant="secondary" onClick={onCancel}>
        {t("cancel")}
      </Button>
    </>
  );
}
