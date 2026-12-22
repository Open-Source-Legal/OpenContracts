- **Flaky WebSocket tests.** Channels' one-second default for connect, receive
  and disconnect could expire on a loaded CI runner. Tests now use
  `opencontractserver/tests/websocket_communicator.py`, which raises only the
  defaults; explicit timeouts and assertions are unchanged.
