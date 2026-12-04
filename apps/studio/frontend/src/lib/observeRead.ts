// An effect or manual refresh owns one read. Its cleanup ignores late callbacks.
export function observeRead<T>(
  request: Promise<T>,
  apply: (value: T) => void,
  fail: (reason: unknown) => void,
  setLoading: (loading: boolean) => void,
): () => void {
  let active = true;
  request
    .then((value) => {
      if (active) apply(value);
    })
    .catch((reason: unknown) => {
      if (active) fail(reason);
    })
    .finally(() => {
      if (active) setLoading(false);
    });
  return () => {
    active = false;
  };
}
