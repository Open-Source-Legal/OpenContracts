/**
 * useRateLimitNotice — what a chat shows when the server refuses a message.
 *
 * The server answers a refused question or approval with a RATE_LIMITED frame
 * and keeps the socket open. By then the chat has already shown the message as
 * sent. `onSent` therefore takes a function that reverses that, and
 * `onRateLimited` calls it. A frame does not say what was refused. The server
 * checks the limit when a message arrives, so it is the last message, and a
 * second frame means the one before it.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { RATE_LIMIT_NOTICE_MIN_MS } from "../assets/configurations/constants";
import { formatElapsedSeconds } from "../utils/formatters";
import type { RateLimitedFrame } from "../utils/websocketAuth";

export interface RateLimitNoticeText {
  /** The server's message, which stays the same. */
  message: string;
  /** "Try again in 42s.", which counts down. */
  retry: string | null;
}

interface UseRateLimitNoticeReturn {
  rateLimitNotice: RateLimitNoticeText | null;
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
  const takeBacksRef = useRef<(() => void)[]>([]);

  const clearRateLimitNotice = useCallback(() => setLimit(null), []);

  const onSent = useCallback((takeBack: () => void = () => {}) => {
    takeBacksRef.current.push(takeBack);
    setLimit(null);
  }, []);

  const onRateLimited = useCallback(
    ({ error, retry_after }: RateLimitedFrame) => {
      takeBacksRef.current.pop()?.();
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

  const seconds = limit ? Math.ceil((limit.retryAt - now) / 1000) : 0;
  const rateLimitNotice = limit && {
    message: limit.error,
    retry:
      seconds > 0 ? `Try again in ${formatElapsedSeconds(seconds)}.` : null,
  };
  return { rateLimitNotice, onRateLimited, onSent, clearRateLimitNotice };
}
