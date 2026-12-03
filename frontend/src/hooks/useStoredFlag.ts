import { useCallback, useState } from 'react';

function read(key: string, fallback: boolean): boolean {
  try {
    const raw = window.localStorage.getItem(key);
    return raw === null ? fallback : raw === '1';
  } catch {
    return fallback;
  }
}

/**
 * A boolean remembered in localStorage (per browser). Storage can be
 * unavailable or throw (private mode, blocked site data), so every access
 * is guarded and the fallback is used instead.
 */
export function useStoredFlag(key: string, fallback = false) {
  const [value, setValue] = useState(() => read(key, fallback));
  const set = useCallback((next: boolean | ((prev: boolean) => boolean)) => {
    setValue(prev => {
      const v = typeof next === 'function' ? next(prev) : next;
      try { window.localStorage.setItem(key, v ? '1' : '0'); } catch { /* storage unavailable */ }
      return v;
    });
  }, [key]);
  return [value, set] as const;
}
