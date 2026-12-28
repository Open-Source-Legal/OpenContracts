- Refused writes are in the audit trail (`walls.AuditEvent`, action `write_refused`), next
  to the changes of rights: who tried, which permission it takes and on which object. They
  were lines in the application log only, and refusals that rest on authorship, the
  superuser role or a filter often left nothing (`shared/refusals.py`,
  `authorization/__init__.py::one_of`, `authorization/roles.py::administers`, `authored`,
  `own_row`). They are stored after the answer, so a rollback does not undo them.
  `AUDIT_REFUSED_WRITES=false` switches them off. `docs/permissioning/ethical_walls.md`
  says what is left out.
