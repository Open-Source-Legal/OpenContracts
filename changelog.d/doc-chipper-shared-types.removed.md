- `opencontractserver/tests/test_doc_chipper_parity.py`. Its last case
  compared the keys of Doc Chipper's copy of the export types with the
  in-tree ones. With one declaration there is nothing to compare;
  `test_contract_data_model.py::DocChipperSharedTypeTests` checks instead
  that the pinned Doc Chipper re-exports the same type objects and enums.
