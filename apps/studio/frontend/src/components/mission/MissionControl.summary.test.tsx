/**
 * MissionControl — the page summary when the attention count is unknown.
 *
 * Most locales format the attention count as a plural, and a plural cannot
 * take a placeholder such as a dash: formatting fails and the page shows the
 * message key instead of a sentence. With the count unknown, the summary uses
 * the line that takes no attention count, and the incomplete-data line below
 * it says why the count is missing.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { IntlProvider } from "use-intl";
import deMessages from "@/messages/de.json";

vi.mock("./useLiveBoard", async () => {
  const { initialBoardState } = await import("./boardReducer");
  return {
    useLiveBoard: () => ({
      ...initialBoardState(),
      dataState: "live",
      systemEmpty: true,
      activeRuns: [{}, {}],
      unacknowledgedAttentionCount: null,
    }),
  };
});
// Only the heading is under test; every section below it renders nothing.
vi.mock("./StaleBadge", () => ({ default: () => null }));
vi.mock("./ZeroState", () => ({ default: () => null }));
vi.mock("./AttentionQueue", () => ({ default: () => null, AttentionQueueSkeleton: () => null }));
vi.mock("./LiveBoard", () => ({ default: () => null, LiveBoardSkeleton: () => null }));
vi.mock("./RecentRuns", () => ({ default: () => null, RecentRunsSkeleton: () => null }));
vi.mock("./Pulse", () => ({ default: () => null, PulseSkeleton: () => null }));
vi.mock("./SpendPanel", () => ({ default: () => null, SpendPanelSkeleton: () => null }));

const { default: MissionControl } = await import("./MissionControl");

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

describe("MissionControl — summary with the attention count unknown", () => {
  it("renders the running count alone in German, with no formatting error", () => {
    const onError = vi.fn();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root!.render(
        <IntlProvider locale="de" messages={deMessages} timeZone="UTC" onError={onError}>
          <MissionControl />
        </IntlProvider>,
      );
    });

    const text = container.textContent ?? "";
    expect(onError, "a message failed to format").not.toHaveBeenCalled();
    expect(text).toContain("2 laufen");
    expect(text).toContain(deMessages.mission.attention.incomplete);
    expect(text).not.toContain("—");
    expect(text).not.toContain("mission.page");
  });
});
