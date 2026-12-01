import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "use-intl";
import Button from "@/components/ui/Button";
import { createEngineDef, updateEngineDef } from "@/lib/api";
import type { EngineBlueprint, EngineCatalogPreset, UpdateEngineDefRequest } from "@/lib/api";

const fieldClass =
  "focus-ring w-full rounded border border-edge bg-surface-base px-2 py-1 text-content-primary";

export default function EnginePresetForm({
  blueprints,
  preset,
  onSaved,
  onCancel,
}: {
  blueprints: EngineBlueprint[];
  preset?: EngineCatalogPreset;
  onSaved: (id: string) => void;
  onCancel: () => void;
}) {
  const t = useTranslations("library.engineCatalog");
  const drawer = useTranslations("library.drawer");
  const [chosenKind, setKind] = useState(preset?.kind ?? "");
  const kind = chosenKind || blueprints[0]?.kind || "";
  const nameInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    nameInput.current?.focus();
  }, []);
  const blueprint = blueprints.find((b) => b.kind === kind);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const busy = useRef(false);
  const sameKind = preset?.kind === kind;
  const budgetFields = (["max_agents", "max_depth"] as const).filter(
    (field) => field !== "max_depth" || blueprint?.topology?.maxDepth.applies !== false,
  );
  // Stored options this form does not show are replaced only on the operator's tick.
  const offersReplace =
    !!preset &&
    (!!preset.unused_option_keys?.length ||
      (preset.options === null && preset.reasons.some((r) => r.startsWith("options_"))));

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!blueprint || busy.current) return;
    const form = new FormData(event.currentTarget);
    const input = (field: string) => String(form.get(field) ?? "");
    const value = (field: string) => input(field).trim();
    const body: UpdateEngineDefRequest = {};
    const name = value("name");
    if (input("name") !== (preset?.name ?? "")) body.name = name;
    if (!sameKind) body.kind = kind;
    for (const field of ["model", "description"] as const) {
      const next = value(field) || null;
      if (input(field) !== (preset?.[field] ?? "")) body[field] = next;
    }
    for (const field of budgetFields) {
      const next = value(field) ? Number(value(field)) : null;
      if (next !== (preset?.[field] ?? null)) body[field] = next;
    }
    if (!sameKind && preset?.max_depth != null && !budgetFields.includes("max_depth")) {
      body.max_depth = null;
    }
    const options: Record<string, string> = {};
    let replaceOptions = !sameKind || form.has("replace-options");
    for (const option of blueprint.options) {
      const raw = input("option." + option.name);
      const changed = raw !== String(preset?.options?.[option.name] ?? "");
      if (changed) replaceOptions = true;
      const next = changed ? raw.trim() : raw;
      if (next) options[option.name] = next;
    }
    if (sameKind && replaceOptions && offersReplace && !form.has("replace-options")) {
      setError(t("replaceOptionsRequired"));
      return;
    }
    if (replaceOptions && (preset || Object.keys(options).length)) body.options = options;
    busy.current = true;
    setSaving(true);
    setError("");
    try {
      if (preset) {
        if (Object.keys(body).length) await updateEngineDef(preset.id, body);
        onSaved(preset.id);
      } else {
        const result = await createEngineDef({ ...body, name, kind });
        onSaved(result.id);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("saveError"));
    } finally {
      busy.current = false;
      setSaving(false);
    }
  }

  return (
    <form className="flex h-full flex-col gap-3 overflow-auto p-4" onSubmit={submit}>
      <h2 className="text-title font-semibold">{preset ? t("editPreset") : t("newPreset")}</h2>
      <label>
        {t("name")}
        <input
          ref={nameInput}
          required
          name="name"
          className={fieldClass}
          defaultValue={preset?.name ?? ""}
        />
      </label>
      <label>
        {t("blueprint")}
        <select
          className={fieldClass}
          required
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          {blueprints.map((b) => (
            <option key={b.kind}>{b.kind}</option>
          ))}
        </select>
      </label>
      <label>
        {drawer("description")}
        <textarea
          className={fieldClass}
          name="description"
          defaultValue={preset?.description ?? ""}
        />
      </label>
      <label>
        {drawer("engineModel")}
        <input className={fieldClass} name="model" defaultValue={preset?.model ?? ""} />
      </label>
      {blueprint &&
        budgetFields.map((field) => (
          <label key={field}>
            {drawer(field === "max_depth" ? "engineMaxDepth" : "engineMaxAgents")}
            <input
              className={fieldClass}
              name={field}
              type="number"
              step={1}
              min={blueprint.common_fields[field].minimum}
              max={blueprint.common_fields[field].maximum}
              defaultValue={preset?.[field] ?? ""}
            />
          </label>
        ))}
      <div key={kind} className="space-y-3">
        {blueprint?.options.map((option) => (
          <label className="block" key={option.name}>
            {option.name}
            <input
              className={fieldClass}
              name={"option." + option.name}
              required={option.required && (!sameKind || !!preset?.options?.[option.name])}
              defaultValue={sameKind ? String(preset?.options?.[option.name] ?? "") : ""}
            />
          </label>
        ))}
      </div>
      {offersReplace ? (
        <label className="flex items-baseline gap-2 text-content-muted">
          <input type="checkbox" name="replace-options" />
          {t("replaceOptions")}
        </label>
      ) : null}
      {error && <p role="alert">{error}</p>}
      <div className="flex gap-2">
        <Button type="submit" variant="primary" disabled={saving || !blueprint}>
          {drawer(saving ? "saving" : "save")}
        </Button>
        <Button onClick={onCancel}>{drawer("cancel")}</Button>
      </div>
    </form>
  );
}
