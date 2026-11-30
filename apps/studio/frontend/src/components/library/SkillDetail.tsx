/**
 * Detail pane for a skill — either a standalone, user-authored skill (full
 * view/edit/save/version-history, via the definitions API) or a skill
 * bundled inside a plugin (read-only, via the plugin-nested endpoint; that
 * content belongs to the plugin, not the user's local skill directory).
 */

import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import {
  DefinitionHistory,
  EditDefinitionActions,
  PreviewVersionActions,
} from "./DefinitionVersionControls";
import { DefinitionUsage } from "./DefinitionUsage";
import { useTranslations } from "use-intl";
import {
  getDefinition,
  getDefinitionVersion,
  getPluginSkill,
  getSkill,
  rollbackDefinition,
  saveDefinition,
  validateSkill,
} from "@/lib/api";
import type {
  DefinitionDetail,
  DefinitionVersion,
  DefinitionVersionDetail,
  SkillDetail as SkillSummaryDetail,
} from "@/lib/api";
import { useInvocationStats } from "@/lib/useInvocationStats";
import DrawerBackButton from "@/components/ui/DrawerBackButton";
import DrawerHeader from "@/components/ui/DrawerHeader";
import SectionLabel from "@/components/ui/SectionLabel";
import Button from "@/components/ui/Button";

const Markdown = lazy(() => import("@/components/ui/Markdown"));

interface SkillDetailProps {
  name: string;
  /** Set when this skill is bundled inside a plugin — read-only, fetched
   * from the plugin's nested endpoint instead of the definitions editor. */
  pluginName?: string;
  onBack?: () => void;
}

export function SkillDetail({ name, pluginName, onBack }: SkillDetailProps) {
  const t = useTranslations("library.drawer");
  const readOnly = pluginName != null;

  const [summary, setSummary] = useState<SkillSummaryDetail | null>(null);
  const [def, setDef] = useState<DefinitionDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [editing, setEditing] = useState(false);
  const [content, setContent] = useState("");
  const [commitMsg, setCommitMsg] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [validationErrors, setValidationErrors] = useState<string[] | null>(null);
  const [savedOk, setSavedOk] = useState(false);

  const [previewVer, setPreviewVer] = useState<DefinitionVersionDetail | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const usage = useInvocationStats("skill", name);

  useEffect(() => {
    let alive = true;
    /* eslint-disable react-hooks/set-state-in-effect -- synchronous resets clear stale state before the async fetch resolves */
    setLoading(true);
    setError(null);
    setSummary(null);
    setDef(null);
    setEditing(false);
    setPreviewVer(null);
    setSaveError(null);
    setValidationErrors(null);
    setSavedOk(false);
    /* eslint-enable react-hooks/set-state-in-effect */

    const fetchSummary = readOnly ? getPluginSkill(pluginName, name) : getSkill(name);
    const fetchDef = readOnly ? Promise.resolve(null) : getDefinition("skill", name);

    Promise.all([fetchSummary, fetchDef])
      .then(([s, d]) => {
        if (!alive) return;
        setSummary(s);
        setDef(d);
        if (d) setContent(d.content);
      })
      .catch((e) => {
        if (alive) setError(e instanceof Error ? e.message : "Failed to load");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });

    return () => {
      alive = false;
    };
  }, [name, pluginName, readOnly]);

  const startEdit = useCallback(() => {
    if (!def) return;
    setContent(def.content);
    setEditing(true);
    setSaveError(null);
    setValidationErrors(null);
    setSavedOk(false);
    setPreviewVer(null);
    setTimeout(() => textareaRef.current?.focus(), 0);
  }, [def]);

  const cancelEdit = useCallback(() => {
    setEditing(false);
    setSaveError(null);
    setValidationErrors(null);
    if (def) setContent(def.content);
    setCommitMsg("");
  }, [def]);

  const handleSave = useCallback(async () => {
    if (!def || saving) return;
    setSaving(true);
    setSaveError(null);
    setValidationErrors(null);
    try {
      const validation = await validateSkill(name, content);
      if (!validation.ok) {
        setValidationErrors(validation.errors ?? [t("skillValidationFailed")]);
        return;
      }
      await saveDefinition("skill", name, content, commitMsg || undefined);
      const [updatedSummary, updatedDef] = await Promise.all([
        getSkill(name),
        getDefinition("skill", name),
      ]);
      setSummary(updatedSummary);
      setDef(updatedDef);
      setContent(updatedDef.content);
      setEditing(false);
      setCommitMsg("");
      setSavedOk(true);
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setSaving(false);
    }
  }, [def, saving, name, content, commitMsg, t]);

  const handleViewVersion = useCallback(
    async (v: DefinitionVersion) => {
      try {
        const d = await getDefinitionVersion("skill", name, v.version);
        setPreviewVer(d);
        setEditing(false);
      } catch {
        /* silent */
      }
    },
    [name],
  );

  const handleRestoreVersion = useCallback(
    async (version: number) => {
      try {
        await rollbackDefinition("skill", name, version);
        const [updatedSummary, updatedDef] = await Promise.all([
          getSkill(name),
          getDefinition("skill", name),
        ]);
        setSummary(updatedSummary);
        setDef(updatedDef);
        setContent(updatedDef.content);
        setPreviewVer(null);
      } catch {
        /* silent */
      }
    },
    [name],
  );

  // In the collapsed layout this pane replaces the list, so Back is offered
  // while it loads or after it failed as well.
  const back = onBack && <DrawerBackButton onClick={onBack}>{t("back")}</DrawerBackButton>;

  if (loading) {
    return (
      <div className="flex h-full flex-col overflow-hidden">
        {back}
        <div className="flex flex-1 items-center justify-center text-meta text-content-muted">
          {t("loading")}
        </div>
      </div>
    );
  }

  if (error || !summary) {
    return (
      <div className="flex h-full flex-col overflow-hidden">
        {back}
        <div className="p-4 text-meta text-status-failure">{error ?? t("notFound")}</div>
      </div>
    );
  }

  const displayBody = previewVer ? previewVer.content : summary.content;

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {back}

      <DrawerHeader
        name={summary.name}
        badge="skill"
        trailing={
          readOnly ? (
            <span
              title={t("pluginOwnedSkillHint")}
              className="rounded border border-edge bg-surface-overlay px-1.5 py-0.5 text-[length:var(--t-xs)] uppercase tracking-[0.08em] text-content-muted"
            >
              {t("readOnly")}
            </span>
          ) : previewVer ? (
            <PreviewVersionActions
              version={previewVer.version}
              onRestore={handleRestoreVersion}
              onBack={() => setPreviewVer(null)}
            />
          ) : editing ? (
            <EditDefinitionActions
              commitMsg={commitMsg}
              onMessage={setCommitMsg}
              saving={saving}
              onSave={handleSave}
              onCancel={cancelEdit}
            />
          ) : (
            <>
              {savedOk && (
                <span className="text-[length:var(--t-xs)] text-status-success">
                  {t("saveDone")}
                </span>
              )}
              {def && def.version != null && (
                <span className="font-data text-[length:var(--t-xs)] text-content-muted">
                  v{def.version}
                </span>
              )}
              <Button size="sm" variant="secondary" onClick={startEdit} disabled={!def}>
                {t("edit")}
              </Button>
            </>
          )
        }
      />

      {summary.path && (
        <div className="shrink-0 border-b border-edge px-4 py-1.5 font-data text-[length:var(--t-xs)] text-content-muted">
          {summary.path}
        </div>
      )}

      {saveError && (
        <div className="shrink-0 border-b border-edge px-4 py-2 text-[length:var(--t-xs)] text-status-failure">
          {saveError}
        </div>
      )}

      {validationErrors && validationErrors.length > 0 && (
        <div className="shrink-0 border-b border-edge px-4 py-2 text-[length:var(--t-xs)] text-status-failure">
          <div>{t("skillValidationFailed")}</div>
          <ul className="ml-4 list-disc">
            {validationErrors.map((err) => (
              <li key={err}>{err}</li>
            ))}
          </ul>
        </div>
      )}

      <div className="flex-1 overflow-auto">
        <div className="flex flex-col gap-4 p-4">
          {summary.description && (
            <p className="text-[length:var(--t-sm)] text-content-secondary">
              {summary.description}
            </p>
          )}

          {summary.allowed_tools.length > 0 && (
            <div>
              <SectionLabel className="mb-1.5">{t("skillTools")}</SectionLabel>
              <div className="flex flex-wrap gap-1.5">
                {summary.allowed_tools.map((tool) => (
                  <span
                    key={tool}
                    className="rounded border border-edge bg-surface-overlay px-1.5 py-0.5 font-data text-[length:var(--t-xs)] text-content-secondary"
                  >
                    {tool}
                  </span>
                ))}
              </div>
            </div>
          )}

          <DefinitionUsage {...usage} />

          {/* Instructions */}
          <div>
            <SectionLabel className="mb-1.5">{t("skillInstructions")}</SectionLabel>
            {editing ? (
              <textarea
                ref={textareaRef}
                value={content}
                onChange={(e) => setContent(e.target.value)}
                spellCheck={false}
                className="w-full resize-none rounded border border-edge bg-surface-base p-3 font-data text-[length:var(--t-sm)] leading-relaxed text-content-primary focus:outline-none"
                style={{ minHeight: "50vh" }}
              />
            ) : displayBody.trim() ? (
              <div className="rounded border border-edge bg-surface-base px-4 py-3">
                <Suspense
                  fallback={
                    <pre className="whitespace-pre-wrap break-words font-data text-[length:var(--t-sm)] leading-relaxed text-content-secondary">
                      {displayBody.trim()}
                    </pre>
                  }
                >
                  <Markdown className="max-w-4xl text-[length:var(--t-sm)]">
                    {displayBody.trim()}
                  </Markdown>
                </Suspense>
              </div>
            ) : (
              <span className="italic text-content-muted">{t("noContent")}</span>
            )}
          </div>
        </div>
      </div>

      {!readOnly && !editing && def && (
        <DefinitionHistory
          versions={def.versions}
          current={def.version}
          preview={previewVer?.version}
          onView={handleViewVersion}
        />
      )}
    </div>
  );
}
