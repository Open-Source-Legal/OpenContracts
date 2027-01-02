import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { COUNT_UP_DURATION_MS } from "../../../../assets/configurations/constants";
import { CountUp } from "../CountUp";

const pass = (ms: number) => act(() => void vi.advanceTimersByTime(ms));
// The clock starts on the first frame, so the last one lands a little late.
const FRAMES = 50;

describe("CountUp", () => {
  beforeEach(() => {
    vi.useFakeTimers({
      toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"],
    });
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("counts from zero to the number, with digits grouped", () => {
    const { container } = render(<CountUp end={12345} />);
    expect(container.textContent).toBe("0");

    pass(COUNT_UP_DURATION_MS / 4);
    const halfway = Number(container.textContent?.replace(",", ""));
    expect(halfway).toBeGreaterThan(0);
    expect(halfway).toBeLessThan(12345);

    pass(COUNT_UP_DURATION_MS + FRAMES);
    expect(container.textContent).toBe("12,345");
  });

  it("counts again when the number changes", () => {
    const { container, rerender } = render(<CountUp end={10} />);
    pass(COUNT_UP_DURATION_MS + FRAMES);
    expect(container.textContent).toBe("10");

    rerender(<CountUp end={2000} />);
    pass(FRAMES);
    expect(container.textContent).not.toBe("2,000");
    pass(COUNT_UP_DURATION_MS + FRAMES);
    expect(container.textContent).toBe("2,000");
  });

  it("stops when it unmounts", () => {
    const { unmount } = render(<CountUp end={10} />);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
