- **Every GraphQL mutation has a place in `tests/permissioning/test_mutations_follow_checks.py`.** `CHANGES` has those
  that change or delete one row. `CALLS` lists the rights that a mutation takes, and runs it without each of them, and
  without all others. `RESERVED` has what is for administrators or for the person that a row belongs to. For a few, a list
  names the module that tests them.
- **Every field without a resolver that returns another row or JSON, on a GraphQL type that stands for a model, is listed
  in `tests/permissioning/test_plain_fields.py`.** For rows, the tests check that whoever reads the one reads the other.
