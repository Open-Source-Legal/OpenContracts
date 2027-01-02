- **`manage.py explain_access` answers for the rules in the app services too**, such as who
  starts an extract in a corpus, appoints its moderators or puts an earlier version of a
  document back. A service adds its rule with `also_decides`
  (`opencontractserver/shared/services/authorization/other_rules.py`), and
  `opencontractserver/tests/architecture/test_explained_rules.py` fails for a rule that is
  not explained. Asked about DELETE, it says whether something that has to stay would go
  along, and for a corpus, a folder or a document whether its service deletes it. Its own questions leave no entries in the audit trail or the access log.
