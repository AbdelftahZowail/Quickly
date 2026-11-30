import { useEffect, useRef } from 'react';

/**
 * setInterval that stops while the tab is hidden.
 *
 * A background tab polling every 30 s keeps the API and the DB working for a
 * screen nobody is looking at. Hidden tabs clear the timer; becoming visible
 * refreshes once and restarts it, so returning to the tab is still fresh.
 */
export function useVisibleInterval(callback, delay, enabled = true) {
  const saved = useRef(callback);

  useEffect(() => {
    saved.current = callback;
  }, [callback]);

  useEffect(() => {
    if (!enabled || !delay) return undefined;

    let id = null;
    const stop = () => {
      if (id !== null) {
        clearInterval(id);
        id = null;
      }
    };
    const start = () => {
      stop();
      id = setInterval(() => {
        if (typeof document === 'undefined' || !document.hidden) saved.current();
      }, delay);
    };

    if (typeof document === 'undefined' || !document.hidden) start();

    const onVisibility = () => {
      if (document.hidden) {
        stop();
      } else {
        saved.current();
        start();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [delay, enabled]);
}
