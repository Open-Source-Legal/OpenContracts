import { useEffect, useState } from "react";

interface UseInViewOptions {
  /** Share of the element that must show, from 0 to 1. */
  threshold?: number;
  /** Grows or shrinks the viewport's edges, as in CSS `margin`. */
  rootMargin?: string;
  /** Stop watching once the element has been in view. */
  unobserveOnEnter?: boolean;
}

interface InViewState {
  inView: boolean;
  /**
   * Where the element moved since the last report: "up" when the user scrolled
   * down. Undefined on the first report.
   */
  scrollDirection: { vertical?: "up" | "down" };
  entry?: IntersectionObserverEntry;
}

/**
 * Reports whether an element is in the viewport. Pass `observe` as its `ref`.
 * Without `IntersectionObserver` (jsdom) the element is never in view.
 */
export function useInView({
  threshold = 0,
  rootMargin,
  unobserveOnEnter = false,
}: UseInViewOptions = {}) {
  const [element, observe] = useState<Element | null>(null);
  const [state, setState] = useState<InViewState>({
    inView: false,
    scrollDirection: {},
  });

  useEffect(() => {
    if (!element || !("IntersectionObserver" in window)) return;

    let previousY: number | undefined;
    const observer = new IntersectionObserver(
      ([entry]) => {
        const { y } = entry.boundingClientRect;
        // An element at the edge intersects with a ratio of 0.
        const inView =
          threshold > 0
            ? entry.intersectionRatio >= threshold
            : entry.isIntersecting;
        const moved = previousY === undefined ? 0 : y - previousY;
        previousY = y;

        if (inView && unobserveOnEnter) observer.disconnect();
        setState({
          inView,
          scrollDirection: moved ? { vertical: moved < 0 ? "up" : "down" } : {},
          entry,
        });
      },
      { threshold, rootMargin }
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [element, threshold, rootMargin, unobserveOnEnter]);

  return { ...state, observe };
}
