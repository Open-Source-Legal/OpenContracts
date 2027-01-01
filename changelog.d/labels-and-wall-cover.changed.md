- **`myPermissions` of a label says whose it is**: its creator changes it, and nobody one that is read-only. Where the
  label is in use is asked when it changes, as before. Whoever reads a label set reads its labels, except for one
  behind a wall of its own (`config/graphql/annotation_types.py`,
  `authorization/labels.py::shown_by_label_sets`). The page of a label set offers to edit or delete a label by that and by the rights to the set
  (`frontend/src/components/labelsets/LabelSetDetailPage.tsx`).
- **What a wall covers follows `Policy.parents`** (`authorization/wall_cover.py::matters_of`), in place of a second table
  of lookups. That module also has what hands walls down and puts them around copies. It was a part of `ethical_walls.py`.
