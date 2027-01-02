- GraphQL mutations decide nothing about access any more: each calls a method of an app
  service, which looks the rows up, checks and does the work. Who can do what is unchanged. `drf_mutation` and `drf_deletion` go through
  `opencontractserver/shared/services/records.py::RecordService`. New services are
  `ModeratorService` and `DiscussionVoteService` (`conversations/services/`),
  `IngestionSourceService` and `PipelineSettingsService` (`documents/services/`) and
  `EnrichmentRunService` (`enrichment/services/enrichment_runs.py`). If `updateColumn`
  refuses a change, its `obj` is null.
  `opencontractserver/tests/architecture/test_mutations_only_translate.py` fails for a
  mutation that asks by itself.
