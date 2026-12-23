- **One notification socket per browser tab (#2731).** Every signed-in tab opened
  two sockets to `/ws/notification-updates/`, for badges and for jobs, and more on
  extract, research and enrichment pages. Each one held a server connection, sent
  its own pings and checked access separately. All users of
  `useNotificationWebSocket` now share one, managed by
  `frontend/src/hooks/useNotificationConnection.ts`.
- **Notifications come back after an expired login (#2731).** When the server
  closed the notification socket or a chat because the login had expired, it
  stayed closed until the tab was reopened. `useWebSocketAuth` now tries again
  when there is a new token.
