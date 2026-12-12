/**
 * AttentionQueue — the status a disposition records as seen.
 *
 * A disposition carries the status the operator saw, and the server refuses an
 * empty one. A gated play can be recorded with an empty status, so its row's
 * reason stands in for it; a row with a status sends that status.
 */
import { afterEach, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { IntlProvider } from "use-intl";
import type { AttentionReadItem } from "@/lib/api";
import enMessages from "@/messages/en.json";
import { attentionBoardSample } from "./attentionBoard.fixture";
import { boardReducer, initialBoardState } from "./boardReducer";

const { putAttentionDisposition } = vi.hoisted(() => ({
  putAttentionDisposition: vi.fn(async () => ({})),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  putAttentionDisposition,
}));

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

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  putAttentionDisposition.mockClear();
});

function activeRows(vector: string): AttentionReadItem[] {
  const vectors: { shared: { id: string; active: AttentionReadItem[] }[] } = JSON.parse(
    readFileSync(
      resolve(__dirname, "../../../../tests/fixtures/attention_projection.json"),
      "utf8",
    ),
  );
  return vectors.shared.find((entry) => entry.id === vector)!.active;
}

async function acknowledge(vector: string, name: string) {
  const board = boardReducer(initialBoardState(), {
    type: "DATA_SAMPLE",
    sample: attentionBoardSample({
      active: activeRows(vector),
      discharged: [],
      unacknowledged_count: 1,
      system_empty: false,
    }),
  });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(
      <IntlProvider locale="en" messages={enMessages}>
        <AttentionQueue
          items={board.attentionItems}
          dischargedItems={board.dischargedAttentionItems}
          unacknowledgedCount={board.unacknowledgedAttentionCount}
          nowSec={board.nowSec}
          dataState="live"
        />
      </IntlProvider>,
    );
  });
  const button = container.querySelector<HTMLButtonElement>(
    `button[aria-label="Acknowledge ${name}"]`,
  );
  expect(button, `no Acknowledge control on ${name}`).not.toBeNull();
  await act(async () => {
    button!.click();
  });
}

it("a gate recorded with an empty status sends its reason as the seen status", async () => {
  await acknowledge("play-null-omitted-and-empty", "t / r");

  expect(putAttentionDisposition).toHaveBeenCalledTimes(1);
  expect(putAttentionDisposition).toHaveBeenCalledWith(
    "play:t:r",
    expect.objectContaining({ state: "acknowledged", sourceStatus: "gated" }),
  );
});

it("a row with a status sends that status, not its reason", async () => {
  await acknowledge("unreadable-play-discharge", "t / approve");

  expect(putAttentionDisposition).toHaveBeenCalledTimes(1);
  expect(putAttentionDisposition).toHaveBeenCalledWith(
    "play:t:approve",
    expect.objectContaining({ state: "acknowledged", sourceStatus: "gate_failed" }),
  );
});

it("an unreadable play records its reason as the seen status", async () => {
  await acknowledge("unreadable-play-discharge", "t / review");

  expect(putAttentionDisposition).toHaveBeenCalledTimes(1);
  expect(putAttentionDisposition).toHaveBeenCalledWith(
    "play:t:review",
    expect.objectContaining({ state: "acknowledged", sourceStatus: "unavailable" }),
  );
});

it("a play readable again offers Acknowledge as a gate", async () => {
  await acknowledge("unreadable-acknowledgement-not-carried-to-gate", "t / back");

  expect(putAttentionDisposition).toHaveBeenCalledTimes(1);
  expect(putAttentionDisposition).toHaveBeenCalledWith(
    "play:t:back",
    expect.objectContaining({ state: "acknowledged", sourceStatus: "gate_failed" }),
  );
});
