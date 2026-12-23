- **Notifications are broadcast after the commit (#2731).** A browser could be
  told about a notification before the row was visible to other connections, and
  about one that was then rolled back.
  `opencontractserver/notifications/signals.py::broadcast_notification_via_websocket`
  now waits for `transaction.on_commit`.
