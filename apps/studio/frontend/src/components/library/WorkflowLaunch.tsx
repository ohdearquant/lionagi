import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "use-intl";
import {
  checkWorkflowRun,
  runWorkflowDef,
  type WorkflowDef,
  type WorkflowProfileMap,
  type WorkflowRunRequest,
} from "@/lib/api";
import Button from "@/components/ui/Button";

interface InputDeclaration {
  type?: string;
  required?: boolean;
  sensitive?: boolean;
}

interface CheckedWorkflow {
  workflowId: string;
  request: WorkflowRunRequest;
  profiles?: WorkflowProfileMap;
  error?: string;
}

export default function WorkflowLaunch({
  workflow,
  dirty,
  onLaunched,
}: {
  workflow: Pick<WorkflowDef, "id" | "spec_json">;
  dirty: boolean;
  onLaunched: (id: string) => void;
}) {
  const t = useTranslations("workflow");
  const tActions = useTranslations("schedules.card");
  const tDaemon = useTranslations("daemon");
  const [values, setValues] = useState("");
  const [baseDir, setBaseDir] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [checked, setChecked] = useState<CheckedWorkflow | null>(null);
  const [launching, setLaunching] = useState(false);
  const busy = useRef(false);
  const mounted = useRef(false);
  const spec = workflow.spec_json;
  const declarations: Record<string, InputDeclaration> = useMemo(
    () =>
      Array.isArray(spec?.inputs)
        ? Object.fromEntries(spec.inputs.map((n) => [n, {}]))
        : (spec?.inputs ?? {}),
    [spec],
  );
  const requiresCwd = spec?.nodes?.some(
    (n) => n.config && "cwd" in n.config && n.config.cwd != null,
  );
  const parsed = useMemo(() => {
    try {
      const inputs = values.trim() ? JSON.parse(values) : {};
      if (!inputs || typeof inputs !== "object" || Array.isArray(inputs))
        return { error: t("inputsObject") };
      if (
        Object.keys(inputs).some(
          (name) => Object.hasOwn(declarations, name) && declarations[name].sensitive,
        )
      )
        return { error: t("sensitiveInput") };
      return {
        request: { inputs, ...(baseDir ? { base_dir: baseDir } : {}), expected_spec: spec },
      };
    } catch {
      return { error: t("inputsObject") };
    }
  }, [values, baseDir, spec, declarations, t]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    const request = parsed.request;
    if (!request || dirty) return;
    const check = { workflowId: workflow.id, request };
    const controller = new AbortController();
    const timer = setTimeout(() => {
      checkWorkflowRun(workflow.id, request, controller.signal).then(
        (result) => {
          if (!controller.signal.aborted)
            setChecked(
              result?.ready === true
                ? { ...check, profiles: result.profiles }
                : { ...check, error: t("loadError") },
            );
        },
        (error) => {
          if (!controller.signal.aborted) setChecked({ ...check, error: error.message });
        },
      );
    }, 200);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [workflow.id, parsed, dirty, attempt, t]);

  const currentCheck =
    checked?.workflowId === workflow.id && checked.request === parsed.request ? checked : null;
  const error = parsed.error ?? currentCheck?.error;
  const ready = !dirty && currentCheck !== null && !error;
  async function launch() {
    if (!ready || !currentCheck || busy.current) return;
    const { request, profiles } = currentCheck;
    busy.current = true;
    setLaunching(true);
    try {
      const result = await runWorkflowDef(
        currentCheck.workflowId,
        profiles === undefined ? request : { ...request, expected_profiles: profiles },
      );
      if (mounted.current) onLaunched(result.run_id);
    } catch (err) {
      if (mounted.current)
        setChecked({
          workflowId: currentCheck.workflowId,
          request,
          error: err instanceof Error ? err.message : t("loadError"),
        });
    } finally {
      busy.current = false;
      if (mounted.current) setLaunching(false);
    }
  }

  return (
    <div className="shrink-0 space-y-2 border-b border-edge px-3 py-2 text-meta">
      {Object.keys(declarations).length > 0 && (
        <label className="block">
          {t("runInputs")} ·{" "}
          {Object.entries(declarations)
            .map(([name, d]) => [name, d.type, d.required ? "*" : ""].filter(Boolean).join(" "))
            .join(", ")}
          <textarea
            value={values}
            disabled={launching}
            onChange={(e) => setValues(e.target.value)}
            rows={2}
            placeholder="{}"
            spellCheck={false}
            className="block w-full rounded border border-edge bg-surface-overlay px-2 font-data"
          />
        </label>
      )}
      {requiresCwd && (
        <label className="block">
          {t("runBaseDir")}
          <input
            value={baseDir}
            disabled={launching}
            onChange={(e) => setBaseDir(e.target.value)}
            className="ml-2 rounded border border-edge bg-surface-overlay px-2 font-data"
          />
        </label>
      )}
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          variant="primary"
          disabled={!ready || launching}
          onClick={() => void launch()}
        >
          {tActions("runNow")}
        </Button>
        {dirty ? (
          <span>{t("saveBeforeRun")}</span>
        ) : error ? (
          <>
            <span role="alert">{error}</span>
            {!parsed.error && (
              <Button
                size="sm"
                onClick={() => {
                  setChecked(null);
                  setAttempt((a) => a + 1);
                }}
              >
                {tDaemon("retry")}
              </Button>
            )}
          </>
        ) : (
          (!ready || launching) && <span role="status">{t("loading")}</span>
        )}
      </div>
    </div>
  );
}
