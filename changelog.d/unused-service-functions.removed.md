- Removed service functions that nothing in the application called:
  `AnnotationService.get_annotations_for_path`, `BadgeService.get_badges_for_user`,
  `FolderCRUDService.search_folders`, `UserService.get_users_for_mention`,
  `ResearchReportService.mark_progress`, `backfill_caml_doc_for_corpus`, and
  `get_corpus_actions_for_corpus`, `get_extracts_for_document` and
  `get_analysis_rows_for_document` on `DocumentActionsService`, whose tests now ask
  `get_document_actions`. Also `CorpusDocumentService.get_corpus_document_by_id`,
  `is_document_in_corpus` and `upload_document_to_corpus`, `FolderCRUDService.get_folder_tree`,
  `DocumentService.get_document_by_id` and `set_document_permissions`, and
  `AuthorityFrontierService.dequeue_for_provider`. The `searchUsersForMention` query is unchanged: it never used
  the service function, which also searched email addresses.
  `reset_pack_config_cache` stays, because tests need it to clear a cache.
