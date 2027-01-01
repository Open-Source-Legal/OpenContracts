- **A document that is given to somebody else stays with them, and its former owner
  loses access.** When an administrator changed the creator of a document, the former
  owner kept their grants on it and could still change and delete it. When a script
  changed the creator of a later version, the document even went back to the former
  owner: the next version belongs to the creator of the first
  (`opencontractserver/documents/versioning.py::add_version`).
  - The admin site now uses the new `DocumentService.change_creator`
    (`opencontractserver/documents/document_service.py`). It moves every version that
    belonged to the former owner and takes back all grants of their own on any
    version. Grants to groups stay. The audit trail records each revoked permission.
  - A version whose slug the new owner already uses gets a new one.
  - Documents that changed hands before this release are not repaired. Change their
    creator to the former owner and back to the new one in the admin site, which
    moves all versions and takes the grants back.
  - Scripts have to call `DocumentService.change_creator`. A bare `save()` still
    changes one version only.
  - Tests: `opencontractserver/tests/permissioning/test_former_creator.py`.
