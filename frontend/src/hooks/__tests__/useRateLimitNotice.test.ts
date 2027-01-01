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
    expect(result.current.rateLimitNotice).toEqual({
      message: "Rate limit exceeded.",
      retry: "Try again in 1m 5s.",
    });
    pass(60);
    expect(result.current.rateLimitNotice).toEqual({
      message: "Rate limit exceeded.",
      retry: "Try again in 5s.",
    });
    pass(5);
    expect(result.current.rateLimitNotice).toBeNull();
  });

  it("stays long enough to read when the wait is short", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    act(() => result.current.onRateLimited(refuse(1)));
    pass(2);
    expect(result.current.rateLimitNotice).toEqual({
      message: "Rate limit exceeded.",
      retry: null,
    });
    pass(3);
    expect(result.current.rateLimitNotice).toBeNull();
  });

  it("takes back one message per refusal, the last one first", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    const takenBack: string[] = [];
    for (const message of ["answered", "second", "third"]) {
      act(() => result.current.onSent(() => takenBack.push(message)));
    }

    act(() => result.current.onRateLimited(refuse(10)));
    expect(takenBack).toEqual(["third"]);
    act(() => result.current.onRateLimited(refuse(10)));
    expect(takenBack).toEqual(["third", "second"]);
  });

  it("goes away with the next message", () => {
    const { result } = renderHook(() => useRateLimitNotice());
    act(() => result.current.onRateLimited(refuse(10)));
    act(() => result.current.onSent(vi.fn()));
    expect(result.current.rateLimitNotice).toBeNull();
  });
});
