import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import Button from "@/components/ui/Button";

import { getEngineCatalogPreset, getInvocation, launchEngine } from "@/lib/api";
import type { EngineBlueprint, EngineCatalogPreset, EnginePresetDetail } from "@/lib/api";
import { deriveFlow } from "@/lib/designer/flow";
import { runDeepLink } from "@/lib/runDeepLink";
import EnginePresetForm from "./EnginePresetForm";

export { EnginePresetForm };

function BlueprintFacts({ blueprint }: { blueprint: EngineBlueprint }) {
  const t = useTranslations("library.engineCatalog");
  const topology = blueprint.topology;
  const flow = useMemo(() => topology && deriveFlow(topology), [topology]);
  return (
    <section className="space-y-2">
      <h3 className="font-semibold">
        {t("blueprint")} · {blueprint.kind}
      </h3>
      <p>
        {blueprint.input.name} · {blueprint.input.help}
      </p>
      <dl>
        {Object.entries(blueprint.common_fields)
          .filter(([name]) => name !== "max_depth" || topology?.maxDepth.applies !== false)
          .map(([name, field]) => (
            <div key={name}>
              <dt className="inline font-mono">{name}</dt>{" "}
              <dd className="inline">
                {field.type}
                {field.minimum != null &&
                  field.maximum != null &&
                  ` · ${field.minimum}–${field.maximum}`}
                {name === "max_depth" &&
                  topology?.maxDepth.meaning &&
                  " · " + topology.maxDepth.meaning}
              </dd>
            </div>
          ))}
      </dl>
      {blueprint.options.length > 0 && (
        <p>
          {t("options")} · {blueprint.options.map((o) => o.name).join(", ")}
        </p>
      )}
      {topology && flow && (
        <>
          <p title={blueprint.topology_version ?? ""}>
            {t("version")} · <code>{blueprint.topology_version?.slice(0, 12)}</code>
          </p>
          <figure>
            <figcaption>
              {t("topology")} · {topology.shape}
            </figcaption>
            <svg
              role="img"
              aria-label={t("topology")}
              viewBox={`0 0 ${flow.width} ${flow.height}`}
              className="w-full max-h-36 text-content-secondary"
            >
              {flow.edges.map((e) => (
                <path key={e.id} d={e.path} fill="none" stroke={e.color} strokeWidth={5} />
              ))}
              {flow.nodes.map((n) => (
                <g key={n.id}>
                  <rect
                    x={n.x}
                    y={n.y}
                    width={n.w}
                    height={n.h}
                    rx={6}
                    className="fill-surface-raised stroke-current"
                    strokeWidth={3}
                  />
                  <text
                    x={n.x + n.w / 2}
                    y={n.y + n.h / 2}
                    textAnchor="middle"
                    dominantBaseline="middle"
                    fontSize={20}
                    fill="currentColor"
                  >
                    {n.label ?? n.id}
                  </text>
                </g>
              ))}
            </svg>
          </figure>
          <details>
            <summary>{t("stages")}</summary>
            <ul>
              {topology.stages.map((s) => (
                <li key={s.id}>
                  {s.label} · {s.role ?? s.kind}
                  {s.emits.length > 0 && " → " + s.emits.join(", ")}
                </li>
              ))}
            </ul>
            <ul>
              {topology.edges.map((e, i) => (
                <li key={i}>
                  {e.from} → {e.to} ·{" "}
                  {[e.on, e.condition, e.bound].filter(Boolean).join(" · ") || e.kind}
                </li>
              ))}
            </ul>
          </details>
          <dl>
            {Object.entries(topology.defaults).map(([key, value]) => (
              <div key={key}>
                <dt className="inline font-mono">{key}</dt> <dd className="inline">{value}</dd>
              </div>
            ))}
          </dl>
        </>
      )}
    </section>
  );
}

function EngineLaunch({
  preset,
  blueprint,
  onSession,
}: {
  preset: EngineCatalogPreset;
  blueprint: EngineBlueprint;
  onSession: () => void;
}) {
  const t = useTranslations("library.engineCatalog");
  const resolveError = t("resolveError");
  const [prompt, setPrompt] = useState("");
  const [invocation, setInvocation] = useState("");
  const [session, setSession] = useState("");
  const [terminal, setTerminal] = useState(false);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const busy = useRef(false);
  const [submitting, setSubmitting] = useState(false);
  useEffect(() => {
    if (!invocation) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function resolveSession() {
      try {
        const result = await getInvocation(invocation);
        if (!active) return;
        const engine = result.sessions.find((s) => s.invocation_kind === "engine");
        if (engine) {
          setSession(engine.id);
          onSession();
        } else if (result.ended_at != null) setTerminal(true);
        else timer = setTimeout(resolveSession, 1500);
      } catch (reason) {
        if (active) setError(reason instanceof Error ? reason.message : resolveError);
      }
    }
    void resolveSession();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [invocation, attempt, onSession, resolveError]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy.current || !prompt.trim()) return;
    busy.current = true;
    setSubmitting(true);
    setError("");
    try {
      const result = await launchEngine({
        action_kind: "engine",
        action_engine_def: preset.id,
        action_prompt: prompt.trim(),
      });
      setInvocation(result.invocation_id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("launchError"));
      busy.current = false;
    } finally {
      setSubmitting(false);
    }
  }
  function reset() {
    busy.current = false;
    setPrompt("");
    setInvocation("");
    setSession("");
    setTerminal(false);
    setError("");
  }
  if (session)
    return (
      <div className="flex items-center gap-3">
        <Link className="underline" {...runDeepLink(session)}>
          {t("openSession")}
        </Link>
        <Button onClick={reset}>{t("launch")}</Button>
      </div>
    );
  if (invocation)
    return (
      <div role="status">
        {terminal ? (
          <>
            {t("noSession")} <Button onClick={reset}>{t("launch")}</Button>
          </>
        ) : error ? (
          <>
            {error}{" "}
            <Button
              onClick={() => {
                setError("");
                setAttempt((n) => n + 1);
              }}
            >
              {t("retry")}
            </Button>
          </>
        ) : (
          t("waitingSession")
        )}
      </div>
    );
  return (
    <form className="space-y-2" onSubmit={submit}>
      <label className="block">
        {blueprint.input.name}
        <textarea
          required
          className="focus-ring block w-full rounded border border-edge bg-surface-base p-2"
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder={blueprint.input.help}
        />
      </label>
      <Button type="submit" variant="primary" disabled={submitting || !prompt.trim()}>
        {t("launch")}
      </Button>
      {error && <p role="alert">{error}</p>}
    </form>
  );
}

export function EngineDetails({
  selection,
  blueprints,
  preset,
  onBack,
  reloadCatalog,
}: {
  selection: { name: string; engineSelection?: "blueprint" | "preset" };
  blueprints: EngineBlueprint[];
  preset?: EngineCatalogPreset;
  onBack: () => void;
  reloadCatalog: (id: string) => void;
}) {
  const t = useTranslations("library.engineCatalog");
  const drawer = useTranslations("library.drawer");
  const isBlueprint = selection.engineSelection === "blueprint";
  const id = isBlueprint
    ? undefined
    : selection.engineSelection === "preset"
      ? selection.name
      : preset?.id;
  const [attempt, setAttempt] = useState(0);
  const [detail, setDetail] = useState<EnginePresetDetail>();
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const refreshDetail = useCallback(() => setAttempt((n) => n + 1), []);
  const row = detail ?? preset;
  const blueprint = blueprints.find((b) => b.kind === (isBlueprint ? selection.name : row?.kind));
  const launchable =
    row?.availability === "available" && /^[a-zA-Z\d_.:/@][a-zA-Z\d_.:/@-]*$/.test(row.id);
  useEffect(() => {
    if (id === undefined) return;
    let active = true;
    getEngineCatalogPreset(id)
      .then((result) => {
        if (active) {
          setDetail(result);
          setError("");
        }
      })
      .catch((reason) => {
        if (active) setError(reason instanceof Error ? reason.message : String(reason));
      });
    return () => {
      active = false;
    };
  }, [id, attempt]);
  if (editing && row)
    return (
      <EnginePresetForm
        blueprints={blueprints}
        preset={row}
        onCancel={() => setEditing(false)}
        onSaved={() => {
          setEditing(false);
          setAttempt((n) => n + 1);
          reloadCatalog(row.id);
        }}
      />
    );
  return (
    <div className="h-full overflow-auto">
      <Button variant="ghost" data-engine-back onClick={onBack}>
        {drawer("back")}
      </Button>
      <div className="space-y-4 p-4">
        {error ? (
          <div role="alert">
            {error} <Button onClick={() => setAttempt((n) => n + 1)}>{t("retry")}</Button>
          </div>
        ) : isBlueprint ? (
          blueprint ? (
            <BlueprintFacts blueprint={blueprint} />
          ) : (
            <p>{drawer("notFound")}</p>
          )
        ) : !row ? (
          <p role={id === undefined ? undefined : "status"}>
            {id === undefined ? drawer("notFound") : drawer("loading")}
          </p>
        ) : (
          <>
            <h2 className="text-title font-semibold">{row.name ?? row.id}</h2>
            <p>
              {t("preset")} · {row.kind}
            </p>
            {row.description && <p>{row.description}</p>}
            <dl>
              {(["model", "max_agents", "max_depth"] as const)
                .filter((k) => k !== "max_depth" || blueprint?.topology?.maxDepth.applies !== false)
                .map((key) => (
                  <div key={key}>
                    <dt className="inline">{key}</dt>{" "}
                    <dd className="inline">{row[key] ?? t("default")}</dd>
                  </div>
                ))}
              {blueprint?.options.map((o) => (
                <div key={o.name}>
                  <dt className="inline">{o.name}</dt>{" "}
                  <dd className="inline">{String(row.options?.[o.name] ?? t("default"))}</dd>
                </div>
              ))}
            </dl>
            <p>
              {launchable ? t("available") : t("unavailable")}
              {row.reasons.length ? " · " + row.reasons.join(", ") : ""}
            </p>
            {blueprint && !!row.id && !row.id.includes("/") && ![".", ".."].includes(row.id) && (
              <Button onClick={() => setEditing(true)}>{drawer("edit")}</Button>
            )}
            {blueprint && <BlueprintFacts blueprint={blueprint} />}
            {detail?.recent_session_ids && (
              <section>
                <h3 className="font-semibold">{t("recent")}</h3>
                {detail.recent_session_ids.length ? (
                  <ul>
                    {detail.recent_session_ids.map((id) => (
                      <li key={id}>
                        <Link className="underline" {...runDeepLink(id)}>
                          {id}
                        </Link>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p>{t("noRecent")}</p>
                )}
              </section>
            )}
            {blueprint && launchable && (
              <EngineLaunch preset={row} blueprint={blueprint} onSession={refreshDetail} />
            )}
          </>
        )}
      </div>
    </div>
  );
}
