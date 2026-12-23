/**
 * useNotificationConnection — the one notification socket of this browser tab.
 *
 * Several components listen for notifications at the same time. The first one
 * to mount owns the socket (via useWebSocketAuth) and passes every message on;
 * the others only listen. When the owner unmounts, the next listener takes
 * over. App.tsx listens for the whole session, so that rarely happens.
 *
 * After the server refuses the socket (e.g. an expired login), a new token or
 * the next component that listens tries again.
 */

import { useEffect, useRef, useSyncExternalStore } from "react";
import { getNotificationUpdatesWebSocket } from "../components/chat/get_websockets";
import { useNetworkStatus } from "./useNetworkStatus";
import type { NotificationUpdateMessage } from "./useNotificationWebSocket";
import { useWebSocketAuth } from "./useWebSocketAuth";

export const PING_FRAME = JSON.stringify({ type: "ping" });

interface NotificationConnection {
  isConnected: boolean;
  isAuthenticated: boolean;
  sessionId: string | null;
  send: (data: string) => boolean;
  reconnect: () => void;
  retryIfRefused: () => void;
}

interface Listener {
  onOpen: () => void;
  onMessage: (message: NotificationUpdateMessage) => void;
}

interface Options extends Listener {
  enabled: boolean;
  /** Ping interval in ms. The owner's value applies. */
  heartbeatInterval: number;
}

const OFFLINE: NotificationConnection = {
  isConnected: false,
  isAuthenticated: false,
  sessionId: null,
  send: () => false,
  reconnect: () => {},
  retryIfRefused: () => {},
};

type Member = { current: Listener };

let members: Member[] = [];
let connection = OFFLINE;
const watchers = new Set<() => void>();

const watch = (watcher: () => void) => {
  watchers.add(watcher);
  return () => {
    watchers.delete(watcher);
  };
};

const announce = () => watchers.forEach((watcher) => watcher());

const update = (changes: Partial<NotificationConnection>) => {
  connection = { ...connection, ...changes };
  announce();
};

const join = (member: Member) => {
  connection.retryIfRefused();
  members = [...members, member];
  announce();
  return () => {
    if (members[0] === member) connection = OFFLINE;
    members = members.filter((other) => other !== member);
    announce();
  };
};

/** Tell every listener. An error in one must not keep the message from others. */
const tellAll = (tell: (listener: Listener) => void) =>
  members.forEach(({ current }) => {
    try {
      tell(current);
    } catch (e) {
      console.error("[useNotificationConnection] Listener failed:", e);
    }
  });

export function useNotificationConnection({
  enabled,
  heartbeatInterval,
  onOpen,
  onMessage,
}: Options): NotificationConnection {
  const listener = useRef({ onOpen, onMessage });
  useEffect(() => {
    listener.current = { onOpen, onMessage };
  }, [onOpen, onMessage]);

  const shared = useSyncExternalStore(watch, () => connection);
  const isOwner = useSyncExternalStore(watch, () => members[0] === listener);
  useEffect(() => (enabled ? join(listener) : undefined), [enabled]);

  const { isConnected, isAuthenticated, send, reconnect, retryIfRefused } =
    useWebSocketAuth({
      url: getNotificationUpdatesWebSocket(),
      enabled: enabled && isOwner,
      // Notifications are inherently per-user; the server rejects
      // anonymous connections. Without this gate the hook would open a
      // token-less socket on app mount, the consumer would close 4001,
      // and reconnects would be suppressed for the rest of the session.
      requireAuth: true,
      onOpen: () => tellAll((member) => member.onOpen()),
      onMessage: (event) => {
        let message: NotificationUpdateMessage;
        try {
          message = JSON.parse(event.data);
        } catch (e) {
          console.error("[useNotificationConnection] Failed to parse:", e);
          return;
        }
        if (message.type === "CONNECTED") {
          update({ sessionId: message.session_id || null });
        }
        tellAll((member) => member.onMessage(message));
      },
    });

  useEffect(() => {
    if (!isOwner) return;
    update({ isConnected, isAuthenticated, send, reconnect, retryIfRefused });
    if (!isConnected) update({ sessionId: null });
  }, [isOwner, isConnected, isAuthenticated, send, reconnect, retryIfRefused]);

  useEffect(() => {
    if (!isConnected) return;
    const heartbeat = setInterval(() => send(PING_FRAME), heartbeatInterval);
    return () => clearInterval(heartbeat);
  }, [isConnected, send, heartbeatInterval]);

  const reconnectIfClosed = () => {
    if (!isConnected) reconnect();
  };
  useNetworkStatus({
    onResume: reconnectIfClosed,
    onOnline: reconnectIfClosed,
    resumeThreshold: 1000,
    enabled: enabled && isOwner,
  });

  return enabled ? shared : OFFLINE;
}
