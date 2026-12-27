- **Metadata that was saved into the cell of an extract is kept.** If an extract had run on
  the metadata schema of a corpus, `setMetadataValue` could overwrite its cell. Metadata is
  now read from cells without an extract only, so migration
  `extracts/0032_metadata_out_of_extract_cells` copies such values into cells of their own.
  Run it with the upgrade, or they will seem to be missing until you do. The cells of the
  extracts stay as they are.
- `annotations(createdWithAnalyzerId:)` works again. It raised an error for every real
  analyzer id, because those are text (`config/graphql/filters.py`).
