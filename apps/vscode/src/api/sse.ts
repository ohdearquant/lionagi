import { readEventStream } from "./_eventStream.js";
import type { StudioEvent } from "./types.js";

export interface SessionStreamResume {
  cursor?: string;
  onCursor?: (cursor: string) => void;
}

/** Stream session events until done or aborted, optionally resuming from a cursor. */
export async function streamSession(
  baseUrl: string,
  sessionId: string,
  token: string | undefined,
  onEvent: (e: StudioEvent) => void,
  signal: AbortSignal,
  resume?: SessionStreamResume,
): Promise<void> {
  const query = new URLSearchParams();
  if (resume?.cursor) {
    query.set("cursor", resume.cursor);
  }
  const suffix = query.toString();
  await readEventStream<StudioEvent>(
    `${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/stream${suffix ? `?${suffix}` : ""}`,
    token,
    signal,
    "Session stream closed before completion",
    (event, frame) => {
      const eventId = frame
        .split("\n")
        .filter((line) => line.startsWith("id:"))
        .map((line) => line.slice(3).trim())
        .at(-1);
      onEvent(event);
      // A throwing consumer leaves the last accepted cursor in place.
      if (eventId && event.type !== "heartbeat" && event.type !== "done") {
        resume?.onCursor?.(eventId);
      }
      return event.type === "done";
    },
  );
}
