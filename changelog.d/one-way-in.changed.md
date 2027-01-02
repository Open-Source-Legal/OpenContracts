- **There is one way in to the rules about access.** A question about any kind of row goes to
  `BaseService`, which now has `owns`, `own_row`, `owned_rows`, `administers`, `one_of`,
  `refused`, `not_found` and others as methods. One that only a certain kind of row has goes to the
  service of its app: moderating (`conversations/services/moderation_rules.py`), folders
  (`corpuses/services/folder_rules.py`), corpus actions (`action_rules.py` there), labels
  (`annotations/services/label_rules.py`), imports
  (`corpuses/services/import_destinations.py`), mentions (`conversations/services/mentions.py`),
  metadata and summaries (`documents/services/document_records.py`) and new versions
  (`documents/services/versions.py`).
- `opencontractserver/shared/services/authorization/` is internal. 39 names may be imported from
  outside, 150 were. `opencontractserver/tests/architecture/test_authorization_boundary.py` lists
  them and fails for a new one. Who can do what is unchanged.
- Some GraphQL mutations looked a row up, or asked about it, before they called the service
  that changes it. One call does both now: `ExtractService.set_up`,
  `AgentConfigurationService.update_agent_by_id`, `CorpusGroupService.update_group_by_id`,
  `LabelService.update`, `CorpusActionService.run_action` and `delete_action`, and
  `import_document_for_user` (`lineage_kwargs["ingestion_source_pk"]`). Their answers
  are the same, except that an upload whose content is no base64 says so before it looks at the
  usage cap and the source.
- `BaseService.none_of(rows, user)` is `BaseService.not_found(user, rows)`.
