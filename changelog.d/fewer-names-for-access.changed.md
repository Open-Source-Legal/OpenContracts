- **Documents in a corpus are five questions in the authorization package**
  (`opencontractserver/shared/services/authorization/corpuses.py`): `active_paths`,
  `covered_paths`, `readable_paths`, `covered_documents` and `documents_in_corpus`. Without a
  corpus they are about all of them, `history=True` is about the past, and `own=True` adds what
  somebody reads by themselves. Six helpers with names of their own are gone.
- **What a row itself gives somebody has one stem**: `by_own_rights`, `rows_by_own_rights` and
  `has_own_rights` (`standard.py`) were `authorized`, `readable`, `authorized_rows`,
  `readable_rows` and `holds`.
- Analyses, extracts, citations and conversations are listed with `BaseService.filter_visible`
  or `allowed`, and not with functions that said the same. `row_by_id` and `parent_rights` have
  no second names any more. Who can do what is unchanged.
