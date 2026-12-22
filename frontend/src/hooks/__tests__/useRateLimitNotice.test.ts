import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "../../test-utils/renderHook";
import { useRateLimitNotice } from "../useRateLimitNotice";

const refuse = (retry_after: number) => ({
  type: "RATE_LIMITED" as const,
  error: "Rate limit exceeded.",
  retry_after,
});

const pass = (seconds: number) =>
  act(() => {
    vi.advanceTimersByTime(seconds * 1000);
  });

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useRateLimitNotice", () => {
  it("counts down to the retry and then disappears", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    expect(result.current.rateLimitNotice).toBeNull();

    act(() => result.current.onRateLimited(refuse(65)));
    expect(result.current.rateLimitNotice).toBe(
      "Rate limit exceeded. Try again in 1m 5s."
    );
    pass(60);
    expect(result.current.rateLimitNotice).toBe(
      "Rate limit exceeded. Try again in 5s."
    );
    pass(5);
    expect(result.current.rateLimitNotice).toBeNull();
  });

  it("stays long enough to read when the wait is short", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    act(() => result.current.onRateLimited(refuse(1)));
    pass(2);
    expect(result.current.rateLimitNotice).toBe("Rate limit exceeded.");
    pass(3);
    expect(result.current.rateLimitNotice).toBeNull();
  });

  it("takes back only the last message, and only once", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    const [answered, refused] = [vi.fn(), vi.fn()];
    act(() => result.current.onSent(answered));
    act(() => result.current.onSent(refused));

    act(() => result.current.onRateLimited(refuse(10)));
    act(() => result.current.onRateLimited(refuse(10)));

    expect(answered).not.toHaveBeenCalled();
    expect(refused).toHaveBeenCalledTimes(1);
  });

  it("goes away with the next message", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    act(() => result.current.onRateLimited(refuse(10)));
    act(() => result.current.onSent());
    expect(result.current.rateLimitNotice).toBeNull();
  });
});
