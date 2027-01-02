"""Custom resolvers for optimized GraphQL field access."""

from __future__ import annotations

from typing import Any

from django.db.models import Q
from graphql.language import ast as gql_ast

from opencontractserver.utils.ids import from_global_id


def _annotations_on(document) -> Any:
    """Everything on ``document``, the structure it shares with its copies included.

    The connection applies READ and the filters in SQL. Pages need a fixed order.
    """
    from opencontractserver.annotations.models import Annotation

    on_it = Q(document_id=document.pk)
    if document.structural_annotation_set_id:
        on_it |= Q(
            document__isnull=True,
            structural=True,
            structural_set_id=document.structural_annotation_set_id,
        )
    return (
        Annotation.objects.filter(on_it)
        .select_related("annotation_label", "creator", "analysis")
        .order_by("pk")
    )


def resolve_doc_annotations(document, info, **kwargs) -> Any:
    """``docAnnotations``. The connection applies the filters and the page to it."""
    given = {key for key, value in kwargs.items() if value not in (None, "", [])}
    if given - {"structural", "corpus_id", "document_id"}:
        return _annotations_on(document)

    from opencontractserver.annotations.services import AnnotationService

    corpus_id = kwargs.get("corpus_id")
    return AnnotationService.get_document_annotations(
        document_id=document.id,
        user=info.context.user,
        structural=kwargs.get("structural"),
        corpus_id=None if corpus_id is None else int(corpus_id),
    )


def _argument_string_value(
    argument: gql_ast.ArgumentNode, variables: dict
) -> str | None:
    """Return the resolved string value of a GraphQL argument node, or None."""
    value_node = argument.value
    if isinstance(value_node, gql_ast.StringValueNode):
        return value_node.value
    if isinstance(value_node, gql_ast.EnumValueNode):
        return value_node.value
    if isinstance(value_node, gql_ast.VariableNode):
        return variables.get(value_node.name.value)
    return None


def _selection_set_iter(
    selection: gql_ast.SelectionNode,
    fragments: dict,
):
    """Yield Field selections directly under ``selection``, traversing fragments."""
    selection_set = getattr(selection, "selection_set", None)
    if selection_set is None:
        return
    for child in selection_set.selections:
        if isinstance(child, gql_ast.FieldNode):
            yield child
        elif isinstance(child, gql_ast.InlineFragmentNode):
            yield from _selection_set_iter(child, fragments)
        elif isinstance(child, gql_ast.FragmentSpreadNode):
            fragment = fragments.get(child.name.value)
            if fragment is not None:
                yield from _selection_set_iter(fragment, fragments)


def way_to(info) -> tuple[str, str]:
    """For ``coming_by``: the query or mutation whose answer this field is a part of, by its
    name and not an alias. The first word is ``list`` for a field of several items."""
    raw = getattr(info, "_raw_info", info)
    root, kind = raw.path, "graphql"
    while root.prev is not None:
        root = root.prev
        if isinstance(root.key, int):
            kind = "list"
    name = next(
        field.name.value
        for field in _selection_set_iter(raw.operation, raw.fragments)
        if (field.alias or field.name).value == root.key
    )
    return kind, name


def _connection_node_fields(info):
    """Yield selections under edges.node, including aliases and fragments."""
    fragments = getattr(info, "fragments", {}) or {}
    for field in getattr(info, "field_nodes", None) or ():
        for edges in _selection_set_iter(field, fragments):
            if edges.name.value == "edges":
                for node in _selection_set_iter(edges, fragments):
                    if node.name.value == "node":
                        yield from _selection_set_iter(node, fragments)


def requested_node_fields(info) -> set[str]:
    """Names of the fields that a query asks of each item of a connection."""
    raw = getattr(info, "_raw_info", info)
    return {field.name.value for field in _connection_node_fields(raw)}


def document_scope_corpus_id(global_id: str | None) -> int | None:
    if not isinstance(global_id, str):
        return None
    type_name, pk = from_global_id(global_id)
    if type_name == "CorpusType" and pk.isascii() and pk.isdecimal() and len(pk) <= 19:
        value = int(pk)
        if 0 < value <= 2**63 - 1:
            return value
    return None


def project_document_capabilities(rows, info):
    """Batch the requested creation decisions in the document page SELECT."""
    from django.db.models import Exists, OuterRef

    from opencontractserver.shared.services.authorization.annotations import (
        creation_paths,
    )

    raw = getattr(info, "_raw_info", info)
    variables = getattr(raw, "variable_values", {}) or {}
    projections = {}
    for child in _connection_node_fields(raw):
        if child.name.value == "hasVersionHistory":
            from opencontractserver.documents.models import Document
            from opencontractserver.shared.services.base import BaseService

            projections["_has_visible_parent"] = Exists(
                BaseService.filter_visible(Document, info.context.user).filter(
                    pk=OuterRef("parent_id")
                )
            )
        if child.name.value != "canCreateAnnotations":
            continue
        for arg in child.arguments or ():
            if arg.name.value != "corpusId":
                continue
            corpus_id = document_scope_corpus_id(_argument_string_value(arg, variables))
            if corpus_id is not None:
                projections[f"_can_create_annotations_{corpus_id}"] = Exists(
                    creation_paths(info.context.user, corpus_id).filter(
                        document_id=OuterRef("pk")
                    )
                )
    return rows.annotate(**projections) if projections else rows


def requests_doc_type_labels(info) -> bool:
    """Whether each listed document is asked for its ``docTypeLabels``.

    ``visible_to_user(with_doc_label_annotations=True)`` then loads them for all
    documents in one query. ``docAnnotations`` narrowed to that type of label, which
    the document cards used to ask for, counts too. Aliases make no difference.
    """
    from opencontractserver.annotations.models import DOC_TYPE_LABEL

    variables = getattr(info, "variable_values", {}) or {}
    for child in _connection_node_fields(info):
        if child.name.value == "docTypeLabels":
            return True
        if child.name.value == "docAnnotations":
            for arg in child.arguments or ():
                if arg.name.value == "annotationLabel_LabelType":
                    if _argument_string_value(arg, variables) == DOC_TYPE_LABEL:
                        return True
    return False


# Legacy alias preserved so external callers that imported the old name keep
# working through the rename. New code should import ``requests_doc_type_labels``.
requests_doc_label_annotations = requests_doc_type_labels
