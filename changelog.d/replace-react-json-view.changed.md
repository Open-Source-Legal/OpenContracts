- Removed `react-json-view` (unreleased since 2021, no React 18 support). JSON
  datacells are viewed with `components/widgets/json/JsonViewer.tsx`
  (`@uiw/react-json-view`) and edited as validated text with
  `components/widgets/json/JsonEditor.tsx`. The grid's JSON dialog now saves
  only on **Save** (it used to save on every tree edit) and is view-only for
  read-only grids.
