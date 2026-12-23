from opencontractserver.utils.metadata_file_parser import parse_csv_metadata
from opencontractserver.utils.relationship_file_parser import parse_csv_relationships


def test_spreadsheet_metadata_retains_short_rows_and_multiline_values():
    result = parse_csv_metadata(
        '\ufeffsource_path,title,description,external_id\r\na.pdf,Lease\r\nb.pdf,Sale,"first\r\nsecond",ref\r\n'
    )
    assert result.is_valid
    assert result.metadata["/a.pdf"].title == "Lease"
    assert result.metadata["/b.pdf"].description == "first\r\nsecond"
    assert result.metadata["/b.pdf"].external_id == "ref"


def test_optional_notes_may_be_omitted_but_required_targets_cannot():
    result = parse_csv_relationships(
        "\ufeffsource_path,relationship_label,target_path,notes\na,amends,b\nb,amends\n"
    )
    assert len(result.relationships) == 1
    assert result.relationships[0].target_path == "/b"
    assert result.errors == ["Row 3: Missing target_path"]


def test_ambiguous_headers_rejected_before_binding_values():
    for result in (
        parse_csv_metadata("source_path,title, TITLE \na,one,two"),
        parse_csv_relationships(
            "source_path,relationship_label,target_path,TARGET_PATH\na,amends,b,c"
        ),
    ):
        assert not result.is_valid
        assert "duplicate" in result.errors[0].lower()
