import io
import zipfile

import pytest

from opencontractserver.utils.metadata_file_parser import (
    parse_csv_metadata,
    parse_metadata_file,
)
from opencontractserver.utils.relationship_file_parser import (
    parse_csv_relationships,
    parse_relationship_file,
)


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


@pytest.mark.parametrize("unused", [",,", ",comment,comment", ", ,,Comment, comment "])
def test_repeated_headers_nobody_reads_do_not_reject_the_file(unused):
    """Spreadsheets export unused columns as empty, and so identical, headers."""
    cells = "," * unused.count(",")
    metadata = parse_csv_metadata(
        f"source_path,title,description{unused}\na.pdf,Lease,Signed{cells}\n"
    )
    assert metadata.is_valid, metadata.errors
    assert metadata.metadata["/a.pdf"].title == "Lease"
    assert metadata.metadata["/a.pdf"].description == "Signed"

    relationships = parse_csv_relationships(
        f"source_path,relationship_label,target_path,notes{unused}\n"
        f"a,amends,b,See 3{cells}\n"
    )
    assert relationships.is_valid, relationships.errors
    assert [(r.target_path, r.notes) for r in relationships.relationships] == [
        ("/b", "See 3")
    ]


def test_cell_under_an_empty_header_is_not_imported_as_notes():
    result = parse_csv_relationships(
        "source_path,relationship_label,target_path,,\na,amends,b,stray,\n"
    )
    assert [(r.notes, r.relationship_type) for r in result.relationships] == [
        (None, "RELATIONSHIP")
    ]


def test_duplicate_header_error_names_the_column():
    metadata = parse_csv_metadata("source_path,Title, title ,,\na,one,two,,")
    assert metadata.errors == ["Duplicate CSV column: title"]
    relationships = parse_csv_relationships(
        "source_path,relationship_label,target_path,notes,Notes,TARGET_PATH\n"
    )
    assert relationships.errors == ["Duplicate CSV columns: target_path, notes"]


def test_excel_utf8_export_is_read_from_the_archive():
    """Through the ZIP readers, with the bytes Excel's "CSV UTF-8" writes."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zip_file:
        zip_file.writestr(
            "meta.csv",
            "source_path,title,description,,\r\n"
            'lease.pdf,Pacht\u00fcbersicht,"Zeile 1\nZeile 2",,\r\n'
            "deed.pdf,Deed\r\n".encode("utf-8-sig"),
        )
        zip_file.writestr(
            "relationships.csv",
            "source_path,relationship_label,target_path,notes,,\r\n"
            "lease.pdf,References,deed.pdf\r\n".encode("utf-8-sig"),
        )
    with zipfile.ZipFile(archive) as zip_file:
        metadata = parse_metadata_file(zip_file, "meta.csv")
        relationships = parse_relationship_file(zip_file, "relationships.csv")

    assert (metadata.errors, metadata.warnings) == ([], [])
    assert metadata.metadata["/lease.pdf"].title == "Pacht\u00fcbersicht"
    assert metadata.metadata["/lease.pdf"].description == "Zeile 1\nZeile 2"
    assert metadata.metadata["/deed.pdf"].title == "Deed"
    assert (relationships.errors, relationships.warnings) == ([], [])
    assert [(r.source_path, r.target_path) for r in relationships.relationships] == [
        ("/lease.pdf", "/deed.pdf")
    ]
