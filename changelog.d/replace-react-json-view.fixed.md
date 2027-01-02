- Editing a JSON datacell through `frontend/src/components/extracts/datagrid/ExtractCellEditor.tsx`
  now works. It passed the old `react-json-view` props (`src`, `onEdit`) to
  `@uiw/react-json-view`, which ignores them, so the editor showed no data. A
  hand-written type declaration hid the mismatch and is deleted.
