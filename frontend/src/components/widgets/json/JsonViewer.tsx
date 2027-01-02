import React from "react";
import JsonView from "@uiw/react-json-view";
import { JSON_VIEWER_COLLAPSE_DEPTH } from "../../../assets/configurations/constants";

interface JsonViewerProps {
  value: object;
}

/** Read-only, collapsible tree view of a JSON object or array. */
export const JsonViewer: React.FC<JsonViewerProps> = ({ value }) => (
  <JsonView
    value={value}
    collapsed={JSON_VIEWER_COLLAPSE_DEPTH}
    displayDataTypes={false}
    enableClipboard={false}
    style={{ padding: "20px" }}
  />
);
