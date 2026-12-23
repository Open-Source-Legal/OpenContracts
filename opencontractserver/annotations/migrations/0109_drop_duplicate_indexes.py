"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "annotation": [
        "annotations_annotat_346f59_idx",
        "annotations_documen_28936f_idx",
        "annotations_corpus__e1789a_idx",
        "annotations_analysi_b0669b_idx",
        "annotations_creator_fb5624_idx",
        "annotations_created_221e33_idx",
        "annotations_created_43bdf3_idx",
        "annotations_structu_3ad1ab_idx",
        "annotations_corpus__78e0c3_idx",
    ],
    "annotationlabel": [
        "annotations_analyze_be375d_idx",
        "annotations_creator_3841c2_idx",
    ],
    "corpusreference": ["annotations_canonic_92d0e7_idx"],
    "labelset": [
        "annotations_title_50a22d_idx",
        "annotations_analyze_0c3d44_idx",
        "annotations_creator_071edd_idx",
    ],
    "note": [
        "annotations_title_04bc21_idx",
        "annotations_documen_577369_idx",
        "annotations_annotat_0dda8b_idx",
        "annotations_creator_93e9c2_idx",
        "annotations_parent__8ae16c_idx",
        "annotations_corpus__816064_idx",
    ],
    "noterevision": [
        "annotations_note_id_9e8739_idx",
        "annotations_author__4a0d3b_idx",
        "annotations_created_448a9d_idx",
    ],
    "relationship": [
        "annotations_relatio_074f72_idx",
        "annotations_corpus__c5066c_idx",
        "annotations_documen_0d3178_idx",
        "annotations_analyze_fd0916_idx",
        "annotations_creator_06b305_idx",
        "annotations_analysi_162b7c_idx",
        "annotations_created_94b87e_idx",
        "annotations_created_9b4ca5_idx",
        "annotations_structu_dbe65e_idx",
    ],
    "structuralannotationset": ["annotations_content_1f8816_idx"],
}


def without(index, table, columns):
    """Drop an index that only a RunSQL migration knows about."""
    return migrations.RunSQL(
        f"DROP INDEX CONCURRENTLY IF EXISTS {index}",
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} ON {table} ({columns})",
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("annotations", "0108_evidence_unique_per_extract")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ] + [
        without(
            "idx_annotation_corpus_creator",
            "annotations_annotation",
            "corpus_id, creator_id",
        ),
        without(
            "idx_annotation_doc_corpus_creator",
            "annotations_annotation",
            "document_id, corpus_id, creator_id",
        ),
        *(
            without(
                index,
                f"annotations_relationship_{end}_annotations",
                "relationship_id, annotation_id",
            )
            for end in ("source", "target")
            for index in (f"idx_rel_{end}_ann", f"idx_rel_{end}_annotations")
        ),
    ]
