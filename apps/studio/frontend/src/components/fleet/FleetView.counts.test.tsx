import { afterEach, describe, expect, it, vi } from "vitest";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { IntlProvider } from "use-intl";
import enMessages from "@/messages/en.json";
import { CountsStrip } from "./FleetView";

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  vi.unstubAllGlobals();
  root = null;
  container = null;
});

function renderCounts(partial: boolean) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(
      <IntlProvider locale="en" messages={enMessages}>
        <CountsStrip orchestrations={3} agents={7} attention={0} partial={partial} />
      </IntlProvider>,
    );
  });
  return container;
}

describe("Fleet counts strip", () => {
  it("says the live work shown is partial when an active read was cut", () => {
    const view = renderCounts(true);
    const note = view.querySelector('[data-testid="fleet-counts-partial"]');
    expect(note?.textContent).toBe(enMessages.fleet.counts.partial);
    expect(view.textContent).toContain("3 orchestrations active");
  });

  it("says nothing more when the whole active set was read", () => {
    const view = renderCounts(false);
    expect(view.querySelector('[data-testid="fleet-counts-partial"]')).toBeNull();
  });
});
