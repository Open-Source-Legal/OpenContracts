- **A label set or corpus with a null `icon_name` now imports.**
  `unpack_label_set_from_export` and `unpack_corpus_from_export`
  (`opencontractserver/utils/packaging.py`) built the icon `ContentFile`
  with `name=None`; Django refuses to save such a file ("File for icon must
  have the name attribute specified to be saved"), the helper caught the
  error and returned `None`, and the label set or corpus was not created.
  The server's own exports write `""`, so only archives written by other
  tools hit this. A null name is now treated as an empty one: no icon.
- **An analyzer label set with icon data but no icon name installs without
  the icon** (`opencontractserver/utils/analyzer.py::install_labels_for_analyzer`).
  It used to save the icon under the file name `None`, and raised on an
  empty name. Covered by `NullIconNameTests` in
  `opencontractserver/tests/test_contract_data_model.py`.
