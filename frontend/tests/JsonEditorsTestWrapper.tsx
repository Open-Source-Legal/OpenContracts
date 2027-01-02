import React, { useState } from "react";
import { CellEditor } from "../src/components/annotator/sidebar/CellEditor";
import { ExtractCellEditor } from "../src/components/extracts/datagrid/ExtractCellEditor";

/** Renders what each editor saved, so tests can assert on it in the DOM. */
const Saved: React.FC<{ value: unknown }> = ({ value }) => (
  <output data-testid="saved">
    {value === undefined ? "" : JSON.stringify(value)}
  </output>
);

export const CellEditorHarness: React.FC<{ value: object }> = ({ value }) => {
  const [saved, setSaved] = useState<unknown>(undefined);
  return (
    <>
      <CellEditor
        value={value}
        onSave={setSaved}
        onClose={() => {}}
        loading={false}
      />
      <Saved value={saved} />
    </>
  );
};

export const ExtractCellEditorHarness: React.FC<{
  value: object | "";
  extractIsList?: boolean;
}> = ({ value, extractIsList = false }) => {
  const [saved, setSaved] = useState<unknown>(undefined);
  return (
    <>
      <ExtractCellEditor
        row={{ col1: value }}
        column={{ key: "col1", name: "Column 1" }}
        onRowChange={(row) => setSaved(row.col1)}
        onClose={() => {}}
        schema={{ type: "object" }}
        extractIsList={extractIsList}
      />
      <Saved value={saved} />
    </>
  );
};
