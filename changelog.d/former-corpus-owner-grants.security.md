- **The former owner of a corpus no longer keeps full control of it.** Creating a
  corpus grants its creator CRUD, PUBLISH and PERMISSION on top of what ownership
  gives. When an administrator changed the creator, those grants stayed, so the
  former owner could still read, edit, delete, publish and share the corpus.
  `Corpus.save` (`opencontractserver/corpuses/models.py`) now takes back all grants
  of their own in the same transaction
  (`CorpusService.withdraw_creator_permissions`), and the audit trail records it.
  Grants to groups stay. The new owner needs no grants.
  - Corpus actions that the former owner set up stop running unless a group still
    gives that person READ and UPDATE, because they run on that person's rights. The
    admin form warns about it next to the field. Share the corpus with them again,
    with READ and UPDATE, to keep the actions going.
  - Upload tokens that the former owner issued already stopped working, unless that
    person is a superuser. Older ones that record no issuer keep working. Revoke by
    hand those that should end.
  - Corpuses that changed hands before this release are not repaired, because
    nothing recorded who owned them. To review who else was granted the right to
    manage a corpus (this leaves out rights through a group):
    `CorpusUserObjectPermission.objects.filter(permission__codename="permission_corpus").exclude(user=F("content_object__creator"))`.
  - Tests: `opencontractserver/tests/permissioning/test_former_creator.py`.
