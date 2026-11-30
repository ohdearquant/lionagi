/** Read complete, JSON-bearing SSE frames until onFrame returns true. */
export async function readEventStream<Event>(
  url: string,
  token: string | undefined,
  signal: AbortSignal,
  eofMessage: string,
  onFrame: (event: Event, frame: string) => boolean,
): Promise<void> {
  const headers: Record<string, string> = {
    Accept: "text/event-stream",
    "Cache-Control": "no-cache",
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  const response = await fetch(url, { method: "GET", headers, signal });
  if (!response.ok) {
    throw new Error(
      `SSE connect failed: ${response.status} ${response.statusText}`,
    );
  }
  if (!response.body) {
    throw new Error("SSE response has no body");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        // Both routes send a terminal frame before an intentional close.
        throw new Error(eofMessage);
      }
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split("\n\n");
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame
          .split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trim());
        if (data.length === 0) {
          continue;
        }
        let event: Event;
        try {
          event = JSON.parse(data.join("\n")) as Event;
        } catch {
          continue;
        }
        if (onFrame(event, frame)) {
          return;
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}
