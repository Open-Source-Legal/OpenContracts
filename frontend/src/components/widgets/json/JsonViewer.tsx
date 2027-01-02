import React from "react";
import JsonView from "@uiw/react-json-view";
import { JSON_VIEWER_COLLAPSE_DEPTH } from "../../../assets/configurations/constants";

interface JsonViewerProps {
  value: object;
  /** Depth at which nodes start collapsed; false expands everything. */
  collapsed?: number | false;
}

/** Read-only, collapsible tree view of a JSON object or array. */
export const JsonViewer: React.FC<JsonViewerProps> = ({
  value,
  collapsed = JSON_VIEWER_COLLAPSE_DEPTH,
}) => (
  <JsonView
    value={value}
    collapsed={collapsed}
    shortenTextAfterLength={0}
    displayDataTypes={false}
    enableClipboard={false}
    style={{ padding: "20px" }}
  />
);
