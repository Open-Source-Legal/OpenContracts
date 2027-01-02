import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useInView } from "../useInView";

class FakeObserver {
  static last: FakeObserver;
  observe = vi.fn();
  disconnect = vi.fn();

  constructor(
    private callback: IntersectionObserverCallback,
    public options: IntersectionObserverInit
  ) {
    FakeObserver.last = this;
  }

  report(y: number, intersectionRatio: number, isIntersecting = true) {
    const entry = {
      boundingClientRect: { y },
      intersectionRatio,
      isIntersecting,
    } as IntersectionObserverEntry;
    act(() => this.callback([entry], this as unknown as IntersectionObserver));
  }
}

const Probe = (props: Parameters<typeof useInView>[0]) => {
  const { observe, inView, scrollDirection } = useInView(props);
  return (
    <div ref={observe} data-testid="probe">
      {`${inView} ${scrollDirection.vertical}`}
    </div>
  );
};

const shown = () => screen.getByTestId("probe").textContent;

describe("useInView", () => {
  beforeEach(() => vi.stubGlobal("IntersectionObserver", FakeObserver));
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("watches the element with the given options until it unmounts", () => {
    const { unmount } = render(
      <Probe threshold={0.25} rootMargin="200px 0px" />
    );
    const observer = FakeObserver.last;

    expect(observer.observe).toHaveBeenCalledWith(screen.getByTestId("probe"));
    expect(observer.options).toEqual({
      threshold: 0.25,
      rootMargin: "200px 0px",
    });

    unmount();
    expect(observer.disconnect).toHaveBeenCalled();
  });

  it("is in view once the threshold is reached", () => {
    render(<Probe threshold={0.25} />);

    FakeObserver.last.report(900, 0.1);
    expect(shown()).toBe("false undefined");
    FakeObserver.last.report(900, 0.25);
    expect(shown()).toBe("true undefined");
  });

  it("counts any overlap when there is no threshold", () => {
    render(<Probe />);

    FakeObserver.last.report(900, 0, true);
    expect(shown()).toBe("true undefined");
    FakeObserver.last.report(900, 0, false);
    expect(shown()).toBe("false undefined");
  });

  it("reports which way the element moved, except the first time", () => {
    render(<Probe threshold={0.25} />);

    FakeObserver.last.report(900, 1);
    expect(shown()).toBe("true undefined");
    FakeObserver.last.report(600, 1);
    expect(shown()).toBe("true up");
    FakeObserver.last.report(800, 1);
    expect(shown()).toBe("true down");
  });

  it("stops watching after the first time in view when asked to", () => {
    render(<Probe threshold={0.25} unobserveOnEnter />);

    FakeObserver.last.report(900, 0);
    expect(FakeObserver.last.disconnect).not.toHaveBeenCalled();
    FakeObserver.last.report(600, 1);
    expect(FakeObserver.last.disconnect).toHaveBeenCalled();
  });

  it("never comes into view where the browser cannot observe", () => {
    vi.unstubAllGlobals();
    expect("IntersectionObserver" in window).toBe(false);

    render(<Probe />);
    expect(shown()).toBe("false undefined");
  });
});
