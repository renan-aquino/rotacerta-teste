import { useCallback, useEffect, useRef, useState } from "react";

export interface PollState<T> {
  data: T | null;
  error: Error | null;
  loading: boolean; // true only until the first result for the current key
  refreshedAt: number | null;
}

/**
 * Fetches on mount, whenever `key` changes, and every `intervalMs`.
 * Keeps the previous data visible while refreshing so the UI does not flicker.
 */
export function usePolling<T>(fn: () => Promise<T>, key: string, intervalMs = 15000): PollState<T> {
  const [state, setState] = useState<PollState<T>>({ data: null, error: null, loading: true, refreshedAt: null });
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const seq = useRef(0);

  const run = useCallback(() => {
    const id = ++seq.current;
    fnRef.current().then(
      (data) => id === seq.current && setState({ data, error: null, loading: false, refreshedAt: Date.now() }),
      (error: Error) => id === seq.current && setState((s) => ({ ...s, error, loading: false })),
    );
  }, []);

  useEffect(() => {
    setState((s) => ({ ...s, data: null, error: null, loading: true }));
    run();
    const t = setInterval(run, intervalMs);
    return () => {
      clearInterval(t);
      seq.current++;
    };
  }, [key, intervalMs, run]);

  return state;
}
