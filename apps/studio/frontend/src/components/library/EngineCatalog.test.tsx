import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { ENGINE_TOPOLOGIES, ENGINE_TOPOLOGY_VERSION } from "@/lib/designer/topology";
import type { EngineBlueprint, EnginePresetDetail } from "@/lib/api";
import { EngineDetails, EnginePresetForm } from "./EngineCatalog";

const api = vi.hoisted(() => ({
  getEngineCatalogPreset: vi.fn(),
  launchEngine: vi.fn(),
  getInvocation: vi.fn(),
  createEngineDef: vi.fn(),
  updateEngineDef: vi.fn(),
}));
vi.mock("@/lib/api", () => api);
vi.mock("use-intl", () => {
  const translate = (key: string) => key;
  return { useTranslations: () => translate };
});
vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, search, children }: { to: string; search: { s: string }; children: ReactNode }) => (
    <a href={to + "?" + new URLSearchParams(search)}>{children}</a>
  ),
}));

const bytes = readFileSync(
  path.resolve(process.cwd(), "../backend/src/lionagi_studio/engine_topologies.json"),
);
const registry = JSON.parse(bytes.toString());
const version = createHash("sha256").update(bytes).digest("hex");
const budget = { type: "integer", nullable: true, minimum: 1, maximum: 100 };
const blueprint: EngineBlueprint = {
  kind: "coding",
  topology: registry.coding,
  topology_version: version,
  input: { name: "spec", help: "Coding specification" },
  options: [{ name: "test_cmd", type: "string", required: true }],
  common_fields: {
    max_depth: budget,
    max_agents: budget,
    model: { type: "string", nullable: true },
  },
};
const preset: EnginePresetDetail = {
  id: "immutable",
  kind: "coding",
  name: "preset",
  model: "old",
  description: "description",
  max_agents: null,
  max_depth: null,
  created_at: 1,
  updated_at: 1,
  options: { test_cmd: "pytest  ", unused: "preserve" },
  availability: "available",
  unused_option_keys: ["unused"],
  reasons: [],
  recent_session_ids: ["historic-session"],
};

let host: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  Object.values(api).forEach((mock) => mock.mockReset());
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});
function setInput(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

it("renders the server topology with the same content version as the offline Designer", async () => {
  expect(ENGINE_TOPOLOGY_VERSION).toBe(version);
  expect(ENGINE_TOPOLOGIES.coding).toEqual(blueprint.topology);
  await act(async () =>
    root.render(
      <EngineDetails
        selection={{ name: "coding", engineSelection: "blueprint" }}
        blueprints={[blueprint]}
        onBack={vi.fn()}
        reloadCatalog={vi.fn()}
      />,
    ),
  );
  expect(host.querySelector("[title]")?.getAttribute("title")).toBe(version);
  expect(host.querySelectorAll("svg g")).toHaveLength(blueprint.topology!.stages.length);
  expect(host.querySelectorAll("input,textarea,[draggable=true]")).toHaveLength(0);
});

it("saves only changed fields, retains legacy options and omits the inapplicable depth knob", async () => {
  api.updateEngineDef.mockResolvedValue({ ok: true });
  const saved = vi.fn();
  await act(async () =>
    root.render(
      <EnginePresetForm
        blueprints={[blueprint]}
        preset={preset}
        onCancel={vi.fn()}
        onSaved={saved}
      />,
    ),
  );
  expect(host.querySelector('[name="max_depth"]')).toBeNull();
  expect(host.querySelector('[name="option.unused"]')).toBeNull();
  await act(async () => {
    setInput(host.querySelector('[name="model"]')!, "");
    setInput(host.querySelector('[name="name"]')!, "renamed");
    host.querySelector("form")!.requestSubmit();
  });
  expect(api.updateEngineDef).toHaveBeenCalledWith("immutable", { name: "renamed", model: null });
  expect(saved).toHaveBeenCalledWith("immutable");
});

it("stops an option edit that would drop unused stored options until the replace box is ticked", async () => {
  api.updateEngineDef.mockResolvedValue({ ok: true });
  const saved = vi.fn();
  await act(async () =>
    root.render(
      <EnginePresetForm
        blueprints={[blueprint]}
        preset={preset}
        onCancel={vi.fn()}
        onSaved={saved}
      />,
    ),
  );
  await act(async () => {
    setInput(host.querySelector('[name="option.test_cmd"]')!, "pytest -q");
    host.querySelector("form")!.requestSubmit();
  });
  expect(api.updateEngineDef).not.toHaveBeenCalled();
  expect(saved).not.toHaveBeenCalled();
  expect(host.querySelector('[role="alert"]')?.textContent).toBe("replaceOptionsRequired");
  await act(async () => {
    host.querySelector<HTMLInputElement>('[name="replace-options"]')!.click();
    host.querySelector("form")!.requestSubmit();
  });
  expect(api.updateEngineDef).toHaveBeenCalledWith("immutable", {
    options: { test_cmd: "pytest -q" },
  });
  expect(saved).toHaveBeenCalledWith("immutable");
});

it("creates a preset with required kind options and persisted budgets", async () => {
  const saved = vi.fn();
  api.createEngineDef.mockResolvedValue({ id: "stable" });
  await act(async () =>
    root.render(<EnginePresetForm blueprints={[blueprint]} onCancel={vi.fn()} onSaved={saved} />),
  );
  expect(host.querySelector<HTMLInputElement>('[name="option.test_cmd"]')!.required).toBe(true);
  await act(async () => {
    setInput(host.querySelector('[name="name"]')!, "test");
    setInput(host.querySelector('[name="max_agents"]')!, "7");
    setInput(host.querySelector('[name="option.test_cmd"]')!, "pytest");
    host.querySelector("form")!.requestSubmit();
  });
  expect(api.createEngineDef).toHaveBeenCalledWith({
    name: "test",
    kind: "coding",
    max_agents: 7,
    options: { test_cmd: "pytest" },
  });
  expect(saved).toHaveBeenCalledWith("stable");
});

it("double submission launches once and links the returned engine signal session and durable history", async () => {
  api.getEngineCatalogPreset.mockResolvedValue(preset);
  api.launchEngine.mockResolvedValue({ invocation_id: "launch-id", action_kind: "engine" });
  api.getInvocation.mockResolvedValue({
    sessions: [
      { id: "worker", invocation_kind: "agent" },
      { id: "signal", invocation_kind: "engine" },
    ],
  });
  await act(async () =>
    root.render(
      <EngineDetails
        selection={{ name: "immutable", engineSelection: "preset" }}
        blueprints={[blueprint]}
        onBack={vi.fn()}
        reloadCatalog={vi.fn()}
      />,
    ),
  );
  expect(host.querySelector('a[href="/fleet?s=historic-session"]')).not.toBeNull();
  await act(async () => setInput(host.querySelector("textarea")!, "build this"));
  await act(async () => {
    const form = host.querySelector("form")!;
    form.requestSubmit();
    form.requestSubmit();
  });
  expect(api.launchEngine).toHaveBeenCalledTimes(1);
  expect(api.launchEngine).toHaveBeenCalledWith({
    action_kind: "engine",
    action_engine_def: "immutable",
    action_prompt: "build this",
  });
  expect(api.getInvocation).toHaveBeenCalledWith("launch-id");
  expect(host.querySelector('a[href="/fleet?s=signal"]')).not.toBeNull();
  expect(host.querySelector('a[href="/fleet?s=launch-id"],a[href="/fleet?s=worker"]')).toBeNull();
});
