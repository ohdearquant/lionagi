import { useState } from "react";
import { useTranslations } from "use-intl";
import {
  getWorkflowRevision,
  type SessionDetail,
  type WorkflowProfileMap,
  type WorkflowRevision,
} from "@/lib/api";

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

export function WorkflowProfileDetails({ profiles }: { profiles?: WorkflowProfileMap }) {
  const t = useTranslations("workflow");
  const tSession = useTranslations("fleet.detail");
  const entries = Object.entries(profiles ?? {});
  if (!entries.length) return null;

  return (
    <details className="min-w-0 rounded border border-edge px-3 py-2 text-meta">
      <summary className="cursor-pointer">{t("recordedProfiles")}</summary>
      <ul className="mt-2 space-y-3">
        {entries.map(([nodeId, profile]) => (
          <li key={nodeId}>
            <p className="break-all font-mono font-semibold">
              <bdi dir="ltr">{nodeId}</bdi>
            </p>
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2">
              <dt>{t("profileSourcePath")}</dt>
              <dd className="break-all font-mono">
                <bdi dir="ltr">{profile.source_path}</bdi>
              </dd>
              <dt>{t("profileContentHash")}</dt>
              <dd className="break-all font-mono">
                <bdi dir="ltr">{profile.content_hash}</bdi>
              </dd>
              <dt>{tSession("model")}</dt>
              <dd className="break-all font-mono">
                <bdi dir="ltr">{profile.model}</bdi>
              </dd>
              <dt>{tSession("effort")}</dt>
              <dd className="break-all font-mono">
                <bdi dir="ltr">{profile.effort ?? "—"}</bdi>
              </dd>
              <dt>{t("profileToolSettings")}</dt>
              <dd>
                <pre dir="ltr" className="whitespace-pre-wrap break-all font-mono">
                  {JSON.stringify(profile.tool_settings, null, 2)}
                </pre>
              </dd>
            </dl>
          </li>
        ))}
      </ul>
    </details>
  );
}
