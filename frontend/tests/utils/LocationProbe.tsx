import React from "react";
import { useLocation } from "react-router-dom";

/** Shows where the app is, for tests of what a click leads to. */
export const LocationProbe: React.FC = () => {
  const { pathname, search } = useLocation();
  return (
    <output data-testid="router-location" style={{ display: "none" }}>
      {pathname + search}
    </output>
  );
};
