/**
 * AttentionQueue — the age of a row whose start is an ISO string.
 *
 * Runs and invocations carry their start as an epoch in seconds, but a gated
 * play carries the start its play state recorded, which can be an ISO string.
 * The row's age must come from the time that string names, and a value that
 * reads as no time at all must show no age.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { IntlProvider } from "use-intl";
import enMessages from "@/messages/en.json";
import { formatElapsed } from "@/lib/elapsed";
import type { AttentionItem } from "./boardReducer";

// The rows are router links, and a bare render has no router context.
vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    children,
    ...rest
  }: {
    to?: string;
    children?: React.ReactNode;
  } & React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a href={typeof to === "string" ? to : undefined} {...rest}>
      {children}
    </a>
  ),
}));

const { default: AttentionQueue } = await import("./AttentionQueue");

function gatedPlay(startedAt: string): AttentionItem {
  return {
    id: "play:t:p",
    kind: "play",
    name: "t / p",
    reason: "gated",
    startedAt,
    href: "/fleet",
    status: "gated",
  };
}

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

function render(item: AttentionItem, nowSec: number) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(
      <IntlProvider locale="en" messages={enMessages}>
        <AttentionQueue
          items={[item]}
          dischargedItems={[]}
          unacknowledgedCount={1}
          nowSec={nowSec}
          dataState="live"
        />
      </IntlProvider>,
    );
  });
  return container.textContent ?? "";
}

describe("AttentionQueue — age of an ISO start", () => {
  it("ages the row from the time the ISO string names", () => {
    const nowSec = Date.parse("2024-01-01T02:05:00Z") / 1000;
    const expected = formatElapsed(2 * 3600 + 5 * 60, { showSeconds: false });
    expect(expected).toBe("2h 5m");

    const text = render(gatedPlay("2024-01-01T00:00:00Z"), nowSec);

    expect(text).toContain("t / p");
    expect(text).toContain(expected);
  });

  it("shows no age for a start that names no time", () => {
    const text = render(gatedPlay("not a time"), 1_900_000_000);

    expect(text).toContain("t / p");
    expect(text).not.toContain("NaN");
    expect(text).toContain("—");
  });
});
