/**
 * AttentionQueue — the heading count and the page summary agree.
 *
 * Mission Control shows two attention numbers a line apart: the page summary
 * ("N need attention") and this section's heading chip. They used to disagree,
 * because the summary counted items still awaiting a disposition while the
 * chip counted every active item, acknowledged ones included. Both were
 * correct by their own definition and both were labelled attention, so the
 * page contradicted itself on its own landing screen.
 *
 * The chip now renders a count passed in from the same value the summary
 * uses. Items that have been answered stay visible as rows — they are still
 * there to undo — but they no longer inflate a heading that says "needs
 * attention".
 *
 * The total remains derivable: reasons outside the actionable set render as
 * digest rows carrying their own per-reason count.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { IntlProvider } from "use-intl";
import type { AttentionDisposition, AttentionReadItem, GatedPlaySummary } from "@/lib/api";
import enMessages from "@/messages/en.json";
import { attentionBoardSample } from "./attentionBoard.fixture";
import { boardReducer, initialBoardState, type AttentionItem } from "./boardReducer";

// Render router links as anchors so the queue can be inspected without a router.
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

function item(id: string, acknowledged: boolean): AttentionItem {
  return {
    id,
    kind: "run",
    name: `run ${id}`,
    reason: "gated",
    startedAt: 1000,
    href: `/fleet?s=${id}`,
    status: "running",
    ...(acknowledged ? { disposition: { state: "acknowledged" } as never } : {}),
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

function render(node: React.ReactElement) {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(
      <IntlProvider locale="en" messages={enMessages}>
        {node}
      </IntlProvider>,
    );
  });
  return container;
}

it.each(["current GET", "404 fallback"])(
  "%s shows an unreadable play with Acknowledge only",
  (path) => {
    // The shared fixture pins both the legacy source rows and the projected response.
    const vectors: {
      shared: {
        id: string;
        input: {
          gated_plays: GatedPlaySummary[];
          dispositions: Record<string, AttentionDisposition>;
        };
        active: AttentionReadItem[];
        discharged: AttentionReadItem[];
      }[];
    } = JSON.parse(
      readFileSync(
        resolve(__dirname, "../../../../tests/fixtures/attention_projection.json"),
        "utf8",
      ),
    );
    const sample = vectors.shared.find((entry) => entry.id === "unreadable-play-discharge")!;
    const board = boardReducer(
      initialBoardState(),
      path === "current GET"
        ? {
            type: "DATA_SAMPLE",
            sample: attentionBoardSample({
              active: sample.active,
              discharged: sample.discharged,
              unacknowledged_count: 2,
              system_empty: false,
            }),
          }
        : {
            type: "DATA_OK",
            nowSec: 2000,
            runs: [],
            invocations: [],
            schedules: [],
            gatedPlays: sample.input.gated_plays,
            dispositions: sample.input.dispositions,
          },
    );
    expect(board.unacknowledgedAttentionCount).toBe(2);
    expect(board.attentionItems[0]).toMatchObject({
      id: "play:t:review",
      reason: "unavailable",
      status: null,
    });
    expect(board.dischargedAttentionItems.map((row) => row.id)).toEqual(["play:t:a"]);
    const el = render(
      <AttentionQueue
        items={board.attentionItems}
        dischargedItems={board.dischargedAttentionItems}
        unacknowledgedCount={board.unacknowledgedAttentionCount}
        nowSec={board.nowSec}
        dataState="live"
      />,
    );
    const unavailable = el.querySelector('[role="group"][aria-label="t / review"]');
    expect(unavailable?.textContent).toContain("Unavailable");
    expect(unavailable?.textContent).not.toContain("awaiting approval");
    expect(
      [...unavailable!.querySelectorAll("button")].map((b) => b.getAttribute("aria-label")),
    ).toEqual(["Acknowledge t / review"]);
    expect(unavailable?.querySelector("a")?.textContent).toBe("t / review");
    expect(unavailable?.querySelectorAll("a")).toHaveLength(1);
    expect(unavailable?.querySelector("a")?.getAttribute("href")).toBe("/fleet");
    const gate = el.querySelector('[role="group"][aria-label="t / approve"]');
    expect(gate?.textContent).toContain("awaiting approval");
    expect(gate?.querySelector("button")?.getAttribute("aria-label")).toBe(
      "Acknowledge t / approve",
    );
    expect(gate?.textContent).toContain("Open →");
  },
);

describe("AttentionQueue — heading count", () => {
  it("counts items awaiting a disposition, not every active item", () => {
    // Eight active items, five of them already answered. The old chip read 8.
    const items = [
      item("a", false),
      item("b", false),
      item("c", false),
      item("d", true),
      item("e", true),
      item("f", true),
      item("g", true),
      item("h", true),
    ];
    const el = render(
      <AttentionQueue
        items={items}
        dischargedItems={[]}
        unacknowledgedCount={3}
        nowSec={2000}
        dataState="live"
      />,
    );

    const heading = el.querySelector('[aria-labelledby="attention-heading"]');
    expect(heading, "the section did not render").not.toBeNull();
    // Scope to the heading row: item rows carry ids and ages that could
    // otherwise supply a stray "3" or "8" and make this pass by accident.
    const headingRow = heading!.firstElementChild;
    const chipText = (headingRow?.textContent ?? "").replace(/\s+/g, " ");

    expect(chipText).toContain("3");
    expect(chipText, "the heading still reflects every active item").not.toContain("8");
  });

  it("keeps answered items visible as rows even though they are not counted", () => {
    const items = [item("a", false), item("b", true), item("c", true)];
    const el = render(
      <AttentionQueue
        items={items}
        dischargedItems={[]}
        unacknowledgedCount={1}
        nowSec={2000}
        dataState="live"
      />,
    );
    const text = el.textContent ?? "";
    // All three are still on the page — the count changed, not the list.
    expect(text).toContain("run a");
    expect(text).toContain("run b");
    expect(text).toContain("run c");
  });
});
