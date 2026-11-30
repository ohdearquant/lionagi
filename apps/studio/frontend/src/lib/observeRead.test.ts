import { describe, expect, it, vi } from "vitest";
import { observeRead } from "./observeRead";

// Wait for the promise chain, including catch and finally, to finish.
const afterSettlement = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

describe("observeRead", () => {
  it("ignores late fulfillment and rejection only for the disposed reads", async () => {
    const applied = vi.fn();
    const failed = vi.fn();
    const setLoading = vi.fn();
    const oldSuccess = observeRead(Promise.resolve("old"), applied, failed, setLoading);
    const oldFailure = observeRead(Promise.reject(new Error("old")), applied, failed, setLoading);
    observeRead(Promise.resolve("current"), applied, failed, setLoading);

    oldSuccess();
    oldFailure();
    await afterSettlement();

    expect(applied.mock.calls).toEqual([["current"]]);
    expect(failed).not.toHaveBeenCalled();
    expect(setLoading.mock.calls).toEqual([[false]]);
  });

  it("rechecks disposal between applying a value and finishing the read", async () => {
    const applied = vi.fn();
    const failed = vi.fn();
    const setLoading = vi.fn();
    const dispose = observeRead(Promise.resolve("value"), applied, failed, setLoading);

    await Promise.resolve();
    expect(applied.mock.calls).toEqual([["value"]]);
    expect(setLoading).not.toHaveBeenCalled();
    dispose();
    await afterSettlement();

    expect(failed).not.toHaveBeenCalled();
    expect(setLoading).not.toHaveBeenCalled();
  });

  it("reports an error from the success callback before clearing loading", async () => {
    const error = new Error("failed to project the result");
    const events: unknown[] = [];
    observeRead(
      Promise.resolve("value"),
      () => {
        throw error;
      },
      (reason) => events.push(reason),
      (loading) => events.push(loading),
    );

    await afterSettlement();
    expect(events).toEqual([error, false]);
  });
});
