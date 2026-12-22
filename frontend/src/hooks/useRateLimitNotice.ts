/**
 * useRateLimitNotice — what a chat shows when the server refuses a message.
 *
 * The server answers a refused question or approval with a RATE_LIMITED frame
 * and keeps the socket open. By then the chat has already shown the message as
 * sent. `onSent` therefore takes a function that reverses that, and
 * `onRateLimited` calls it. A frame does not say what was refused; it is the
 * last message, because the server checks the limit when a message arrives.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { RATE_LIMIT_NOTICE_MIN_MS } from "../assets/configurations/constants";
import { formatElapsedSeconds } from "../utils/formatters";
import type { RateLimitedFrame } from "../utils/websocketAuth";

interface UseRateLimitNoticeReturn {
  /** The server's message and the time left, or null. */
  rateLimitNotice: string | null;
  /** Pass to `useWebSocketAuth`. */
  onRateLimited: (frame: RateLimitedFrame) => void;
  /** Call after each message with a function that takes it back. */
  onSent: (takeBack?: () => void) => void;
  clearRateLimitNotice: () => void;
}

export function useRateLimitNotice(): UseRateLimitNoticeReturn {
  const [limit, setLimit] = useState<{
    error: string;
    retryAt: number;
    hideAt: number;
  } | null>(null);
  const [now, setNow] = useState(0);
  const takeBackRef = useRef<(() => void) | undefined>(undefined);

  const clearRateLimitNotice = useCallback(() => setLimit(null), []);

  const onSent = useCallback((takeBack?: () => void) => {
    takeBackRef.current = takeBack;
    setLimit(null);
  }, []);

  const onRateLimited = useCallback(
    ({ error, retry_after }: RateLimitedFrame) => {
      takeBackRef.current?.();
      takeBackRef.current = undefined;
      const received = Date.now();
      const retryAt = received + retry_after * 1000;
      setNow(received);
      setLimit({
        error,
        retryAt,
        hideAt: Math.max(retryAt, received + RATE_LIMIT_NOTICE_MIN_MS),
      });
    },
    []
  );

  useEffect(() => {
    if (!limit) return;
    const timer = setInterval(() => {
      setNow(Date.now());
      if (Date.now() >= limit.hideAt) setLimit(null);
    }, 1000);
    return () => clearInterval(timer);
  }, [limit]);

  let rateLimitNotice: string | null = null;
  if (limit) {
    const seconds = Math.ceil((limit.retryAt - now) / 1000);
    rateLimitNotice =
      seconds > 0
        ? `${limit.error} Try again in ${formatElapsedSeconds(seconds)}.`
        : limit.error;
  }
  return { rateLimitNotice, onRateLimited, onSent, clearRateLimitNotice };
}
