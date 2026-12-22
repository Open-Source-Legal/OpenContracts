- **One notification socket per browser tab (#2731).** Every signed-in tab opened
  two sockets to `/ws/notification-updates/`, for badges and for jobs, and more on
  extract, research and enrichment pages. Each one held a server connection, sent
  its own pings and checked access separately. All users of
  `useNotificationWebSocket` now share one, managed by
  `frontend/src/hooks/useNotificationConnection.ts`.
