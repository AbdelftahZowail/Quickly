import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { api } from '../api';
import { useAuth } from './AuthContext';
import { useVisibleInterval } from '../utils/useVisibleInterval';

const NotificationsContext = createContext({ count: 0, refresh: () => {} });

/**
 * Provides the global unread notification count for the notification center.
 *
 * The count is refreshed:
 *  - on mount
 *  - whenever the window regains focus (so switching back from another tab/page updates it)
 *  - every 30 seconds as a fallback
 *  - manually via the `refresh` function returned by the hook
 */
export function NotificationsProvider({ children }) {
  const [count, setCount] = useState(0);
  // This provider is mounted above AppRoutes (even on /login), so it must
  // not hit the authenticated endpoint while logged out – that 401 would
  // trigger a refresh attempt + redirect on every mount/poll.
  const { user } = useAuth();

  const refresh = useCallback(async () => {
    if (!user) return;
    try {
      const data = await api.get('/notifications/unread-count');
      setCount(Number(data?.unread ?? 0));
    } catch {
      // ignore fetch errors – badge count is non-critical
    }
  }, [user]);

  useEffect(() => {
    if (!user) setCount(0);
    else refresh();
  }, [refresh, user]);

  // Polling fallback every 30 s, paused while the tab is hidden.
  useVisibleInterval(refresh, 30_000, Boolean(user));

  // Refresh when the window regains focus (e.g. user switches back from Notifications page).
  useEffect(() => {
    if (!user) return;
    const onFocus = () => refresh();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [refresh, user]);

  return (
    <NotificationsContext.Provider value={{ count, refresh }}>
      {children}
    </NotificationsContext.Provider>
  );
}

export function useNotifications() {
  return useContext(NotificationsContext);
}
