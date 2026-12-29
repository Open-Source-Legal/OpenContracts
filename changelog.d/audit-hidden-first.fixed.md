- **What somebody could not read comes first when one request is refused too often.** The
  audit trail keeps `MAX_REFUSALS_AT_ONCE` refusals of a request and kept the first ones,
  so harmless refusals could crowd out the others. `Refusals._store`
  (`opencontractserver/shared/refusals.py`) now stores those about objects that the person
  cannot read before the rest.
