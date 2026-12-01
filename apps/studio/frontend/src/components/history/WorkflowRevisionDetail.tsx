import { useState } from "react";
import { useTranslations } from "use-intl";
import { getWorkflowRevision, type SessionDetail, type WorkflowRevision } from "@/lib/api";

/** The parent keys this disclosure by revision so navigation also resets a pending read. */
export function WorkflowRevisionDetail({ session }: { session: SessionDetail }) {
  const t = useTranslations("workflow");
  const [revision, setRevision] = useState<WorkflowRevision | null>(null);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  const definitionId = session.workflow_def_id;
  const revisionNumber = session.workflow_revision;
  const name = session.workflow_def_name || definitionId;
  if (!name) return null;
  if (!session.workflow_revision_id || !definitionId || revisionNumber == null) {
    return <p className="text-meta text-content-secondary">{t("unpinnedRevision", { name })}</p>;
  }

  async function loadRevision(defId: string, revision: number) {
    setPending(true);
    setFailed(false);
    try {
      setRevision(await getWorkflowRevision(defId, revision));
    } catch {
      setFailed(true);
    } finally {
      setPending(false);
    }
  }

  return (
    <details
      className="min-w-0 rounded border border-edge px-3 py-2 text-meta"
      onToggle={(event) => {
        if (event.currentTarget.open && !revision && !pending) {
          void loadRevision(definitionId, revisionNumber);
        }
      }}
    >
      <summary className="cursor-pointer break-words">
        {t("pinnedRevision", { name, version: revisionNumber })}
      </summary>
      <p className="break-all font-mono">{session.workflow_content_hash}</p>
      {pending && <p role="status">{t("loading")}</p>}
      {failed && <p role="alert">{t("loadError")}</p>}
      {revision && (
        <pre className="max-h-80 overflow-auto">{JSON.stringify(revision.spec_json, null, 2)}</pre>
      )}
    </details>
  );
}
