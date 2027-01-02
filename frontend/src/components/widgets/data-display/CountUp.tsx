import { useEffect, useState } from "react";

import { COUNT_UP_DURATION_MS } from "../../../assets/configurations/constants";

/** Fast at first, then slowing down; reaches 1 when `progress` does. */
const easeOutExpo = (progress: number) =>
  progress >= 1 ? 1 : 1 - Math.pow(2, -10 * progress);

/** A whole number that counts up from zero, again whenever it changes. */
export const CountUp = ({ end }: { end: number }) => {
  const [shown, setShown] = useState(0);

  useEffect(() => {
    let frame: number;
    let startedAt: number | undefined;
    const step = (now: number) => {
      startedAt ??= now;
      const progress = (now - startedAt) / COUNT_UP_DURATION_MS;
      setShown(end * easeOutExpo(progress));
      if (progress < 1) frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [end]);

  return <span>{Math.round(shown).toLocaleString("en-US")}</span>;
};
