import { act } from "react";
import { createRoot } from "react-dom/client";
import { IntlProvider } from "use-intl";
import { expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import type { WorkflowDef } from "@/lib/api";
import WorkflowLaunch from "./WorkflowLaunch";

const api = vi.hoisted(() => ({ checkWorkflowRun: vi.fn(), runWorkflowDef: vi.fn() }));
vi.mock("@/lib/api", () => api);

it("admits only the current argument check and keeps sensitive values out of requests", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  const root = createRoot(host);
  const workflow: WorkflowDef = JSON.parse(
    JSON.stringify({
      id: "saved",
      spec_json: {
        version: 2,
        nodes: [],
        edges: [],
        inputs: {
          count: { type: "integer", required: true },
          token: { type: "string", sensitive: true },
        },
        outputs: {},
      },
    }),
  );
  const launched = vi.fn();
  const pending: ((v: { ready: boolean }) => void)[] = [];
  api.checkWorkflowRun.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));
  api.runWorkflowDef.mockResolvedValue({ run_id: "actual-run", status: "completed" });
  const render = async (dirty: boolean) => {
    await act(async () =>
      root.render(
        <IntlProvider locale="en" messages={en}>
          <WorkflowLaunch workflow={workflow} dirty={dirty} onLaunched={launched} />
        </IntlProvider>,
      ),
    );
  };
  const fill = async (value: string) => {
    const area = host.querySelector("textarea")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
        area,
        value,
      );
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => vi.advanceTimersByTimeAsync(250));
  };
  const button = () => host.querySelector("button")!;
  try {
    await render(false);
    await act(async () => vi.advanceTimersByTimeAsync(250));
    expect(host.textContent).toContain("count integer *");
    await fill('{"token":"synthetic"}');
    expect(host.textContent).toContain("reference resolver");
    expect(api.checkWorkflowRun).toHaveBeenCalledTimes(1);
    await fill('{"count":3}');
    await act(async () => pending[0]({ ready: true }));
    expect(button().disabled).toBe(true);
    await act(async () => pending[1]({ ready: true }));
    expect(button().disabled).toBe(false);
    await render(true);
    expect(button().disabled).toBe(true);
    await render(false);
    await act(async () => button().click());
    expect(api.runWorkflowDef).toHaveBeenCalledWith("saved", {
      inputs: { count: 3 },
      expected_spec: workflow.spec_json,
    });
    expect(launched).toHaveBeenCalledWith("actual-run");
  } finally {
    act(() => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
