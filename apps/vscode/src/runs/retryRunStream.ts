// Retargeting a panel replaces its controller. Each subscription owns the signal
// captured at open time, including while it waits for a dropped connection.
export async function retryRunStream(
  signal: AbortSignal,
  subscribe: (signal: AbortSignal) => Promise<void>,
  onError: (message: string) => void
): Promise<void> {
  for (let attempt = 0; !signal.aborted; attempt++) {
    try {
      await subscribe(signal);
      return;
    } catch (err) {
      if (signal.aborted) {
        return;
      }
      if (attempt === 3) {
        onError(err instanceof Error ? err.message : String(err));
        return;
      }
      await new Promise<void>((resolve) => {
        const onAbort = (): void => {
          clearTimeout(timer);
          resolve();
        };
        const timer = setTimeout(() => {
          signal.removeEventListener("abort", onAbort);
          resolve();
        }, 1000 * 2 ** attempt);
        signal.addEventListener("abort", onAbort, { once: true });
      });
    }
  }
}
