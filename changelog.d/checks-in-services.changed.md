- GraphQL mutations decide nothing about access any more: each calls one method of an app
  service, which looks the rows up, checks and does the work, and returns a `ServiceResult`.
  Who can do what is unchanged. `drf_mutation` and `drf_deletion` go through
  `opencontractserver/shared/services/records.py::RecordService`. New services are
  `ModeratorService` and `DiscussionVoteService` (`conversations/services/`),
  `IngestionSourceService` and `PipelineSettingsService` (`documents/services/`).
  `opencontractserver/tests/architecture/test_mutations_only_translate.py` fails for a
  mutation that asks by itself.
