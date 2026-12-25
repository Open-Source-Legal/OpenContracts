- **Every GraphQL mutation that saves a label refuses the same values and names the
  problem.** The rules are now in `LabelInputSerializer`
  (`config/graphql/annotation_serializers.py`), which replaces `validate_color` and
  `config/graphql/validation_utils.py`.
  - `smartLabelSearchOrCreate` (`config/graphql/smart_label_mutations.py`) stored an unknown
    `labelType` and a text of only spaces, and answered a text of more than 128 characters
    with a database error, which the label selector showed as "Failed to create label". It
    also removes spaces around the text now, so " Termination" finds "Termination" instead of
    creating a second label. A search without `createIfNotFound` saves nothing and is not
    checked, its unused `color` included.
  - `updateAnnotationLabel` (`config/graphql/label_mutations.py`) stored any color, such as
    `red;}`.
  - Imports and parsers still accept named colors: parsers label structure "grey", and exports
    contain those labels. Such a label can still be edited; only a new color has to be a hex
    code.
