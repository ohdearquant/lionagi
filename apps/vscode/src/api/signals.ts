import { readEventStream } from "./_eventStream.js";
import type { SignalStreamEvent } from "./types.js";

/** Replay persisted signals from sequence zero, then poll until done or aborted. */
export async function streamSignals(
  baseUrl: string,
  sessionId: string,
  token: string | undefined,
  onEvent: (e: SignalStreamEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  await readEventStream<SignalStreamEvent>(
    `${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/signals`,
    token,
    signal,
    "Signal stream closed before completion",
    (event) => {
      onEvent(event);
      return "type" in event && event.type === "done";
    },
  );
}
