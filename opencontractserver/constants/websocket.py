"""WebSocket runtime constants."""

# Threads that run blocking work, mostly database queries, for WebSockets. Each
# socket is pinned to one of them. Without them asgiref runs that work for every
# socket in the process on a single thread. A thread holds at most one database
# connection, so this also bounds the connections a process opens for sockets.
WEBSOCKET_DATABASE_THREADS = 8

# Per socket, in addition to the active turn. Keep a small backlog for bursts
# even if rate limiting is disabled or a turn spans several rate windows.
AGENT_MAX_PENDING_TURNS = 4

# How often a reply in a thread is published while the agent writes it. One
# message per token would send hundreds of Redis messages for every reply, each
# to every viewer. At this pace the text still appears to flow.
AGENT_STREAM_PUBLISH_INTERVAL_SECONDS = 0.1

# How long an agent turn may keep running after its client disconnects, so that
# a nearly finished answer is still saved. Keep it below Daphne's
# ``--application-close-timeout`` (10s by default), after which Daphne cancels
# the connection without running its cleanup.
AGENT_TURN_DISCONNECT_GRACE_SECONDS = 8.0
